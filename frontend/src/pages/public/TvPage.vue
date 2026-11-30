<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { api } from '@/api/client'
import ChessBoard from '@/components/chess/ChessBoard.vue'
import type { Color, Variant } from '@/components/chess/chess'
import type { CrossTableGame, GameRecord, MoveRecord, OpeningRecord, TimeControl } from '@/components/public/types'
import { tournamentPath } from '@/router/publicUrls'

interface Channel {
  source?: 'production'
  name: string
  engine_ids: number[]
  games: Array<CrossTableGame & { variant: Variant }>
  tournaments: Array<{ id: number; name: string; variant: Variant; time_control: TimeControl }>
  scores: Array<{ opponent: string; side: Color | null; result: 'win' | 'draw' | 'loss'; count: number }>
  recent: GameRecord[]
}
interface Playback {
  game: GameRecord
  opening: OpeningRecord | null
  moves: MoveRecord[]
  variant: Variant
  tournament: string
  time_control: TimeControl
  pair_id: number | null
}
const route = useRoute()
const slug = computed(() => String(route.params.slug || ''))
const channels = ref<Array<{ slug: string; name: string; live: number }>>([])
const source = ref('')
const channel = ref<Channel | null>(null)
const playback = ref<Playback | null>(null)
const search = ref('')
const opponent = ref('')
const tournament = ref('')
const colour = ref('')
const paired = ref(false)
const paused = ref(false)
const speed = ref(1)
const flipped = ref(false)
const spoilerFree = ref(false)
const elapsed = ref(0)
const error = ref('')
const loading = ref(true)
const selecting = ref(false)
const connected = ref(true)
const root = ref<HTMLElement | null>(null)
const now = ref(performance.now())
const watched = new Set<string>()
let poll: number | undefined
let ticker: number | undefined
let controller = new AbortController()
let selection = 0
let polling = false
let finishAt = 0
let lastTick = performance.now()
const directory = computed(() => channels.value.filter(item => item.name.toLowerCase().includes(search.value.toLowerCase())))
const isHero = (id: unknown) => channel.value?.engine_ids.includes(Number(id)) ?? false
const gameLink = (id: string | number, gameId?: string | number) => source.value === 'production'
  ? `https://cope-chess.live/tournaments/${id}${gameId ? `/games/${gameId}` : ''}`
  : tournamentPath(id, gameId ? { gameId } : {})
const heroSide = (game: GameRecord): Color => isHero(game.white_engine_id) ? 'white' : 'black'
const opponentName = (game: GameRecord) => heroSide(game) === 'white' ? game.black_name || '—' : game.white_name || '—'
const orientation = computed<Color>(() => {
  const side = playback.value ? heroSide(playback.value.game) : 'white'
  return flipped.value ? side === 'white' ? 'black' : 'white' : side
})
const opponents = computed(() => [...new Set(channel.value?.games.map(opponentName) || [])].sort())
const candidates = computed(() => [...(channel.value?.games || [])].filter(game => !watched.has(String(game.id))).sort((a, b) => {
  const priority = (game: GameRecord) => Number(Boolean(opponent.value) && opponentName(game) === opponent.value) * 4
    + Number(Boolean(tournament.value) && String(game.tournament_id) === tournament.value) * 2
    + Number(Boolean(colour.value) && heroSide(game) === colour.value)
  return priority(b) - priority(a) || (a.started_at || '').localeCompare(b.started_at || '') || Number(a.id) - Number(b.id)
}))
const timings = computed(() => {
  let total = 0
  return (playback.value?.moves || []).map(move => {
    total += move.is_book ? 0 : Math.max(0, move.time_ms ?? 1000)
    return total
  })
})
const ply = computed(() => {
  let index = 0
  while (index < timings.value.length && timings.value[index]! <= elapsed.value) index++
  return index
})
const visibleMoves = computed(() => playback.value?.moves.slice(0, ply.value) || [])
const done = computed(() => Boolean(playback.value && !['live', 'assigned', 'pending'].includes(playback.value.game.status)))
const caughtUp = computed(() => !done.value && ply.value === playback.value?.moves.length)
const finished = computed(() => done.value && ply.value === playback.value?.moves.length)
const status = computed(() => paused.value ? 'Paused' : finished.value ? playback.value?.game.result || 'Finished' : caughtUp.value ? 'Live' : 'Replay')
const currentMove = computed(() => visibleMoves.value.at(-1))
const graph = computed(() => visibleMoves.value.flatMap((move, index) => {
  const value = cp(move)
  return value == null ? [] : [`${index ? 'L' : 'M'}${(index / Math.max(1, visibleMoves.value.length - 1) * 260).toFixed(1)},${(40 - Math.tanh(value * (move.ply % 2 ? 1 : -1) / 450) * 34).toFixed(1)}`]
}).join(' ').replace(/^L/, 'M'))
const totals = computed(() => (channel.value?.scores || []).reduce((value, row) => {
  value[row.result] += row.count
  return value
}, { win: 0, draw: 0, loss: 0 }))
const played = computed(() => totals.value.win + totals.value.draw + totals.value.loss)
const score = computed(() => played.value ? ((totals.value.win + totals.value.draw / 2) / played.value * 100).toFixed(1) : '—')
const matchups = computed(() => {
  const rows = new Map<string, { name: string; win: number; draw: number; loss: number }>()
  for (const item of channel.value?.scores || []) {
    const row = rows.get(item.opponent) || { name: item.opponent, win: 0, draw: 0, loss: 0 }
    row[item.result] += item.count
    rows.set(item.opponent, row)
  }
  return [...rows.values()].sort((a, b) => b.win + b.draw + b.loss - a.win - a.draw - a.loss)
})
const lastFor = (side: Color) => [...visibleMoves.value].reverse().find(move => (move.ply % 2 === 1 ? 'white' : 'black') === side)
const cp = (move?: { eval_cp?: number | null; eval_mate?: number | null } | null) => move?.eval_mate != null ? Math.sign(move.eval_mate) * 10000 : move?.eval_cp ?? null
const evaluation = (move?: { eval_cp?: number | null; eval_mate?: number | null } | null, sign = 1) => {
  if (move?.eval_mate != null) return `M${move.eval_mate * sign}`
  if (move?.eval_cp == null) return '—'
  const value = move.eval_cp * sign / 100
  return `${value > 0 ? '+' : ''}${value.toFixed(2)}`
}
const focusedCp = computed(() => cp(currentMove.value) == null ? null : cp(currentMove.value)! * (currentMove.value!.ply % 2 ? 1 : -1))
const barHeight = (value: number | null) => value == null ? 50 : 50 + 46 * Math.tanh(value / 450)
const miniCp = (game: CrossTableGame) => {
  const side = game.ply % 2 ? 'white' : 'black'
  const value = cp(game.evaluations?.[side])
  return value == null ? null : value * (side === 'white' ? 1 : -1)
}
function clock(side: Color): string {
  const control = playback.value?.time_control
  let value = lastFor(side)?.clock_after_ms ?? (control && 'initial_ms' in control ? control.initial_ms : null)
  if (value == null) return '—'
  const next = playback.value?.moves[ply.value]
  if (!finished.value && next && (next.ply % 2 ? 'white' : 'black') === side) {
    value -= Math.max(0, elapsed.value - (timings.value[ply.value - 1] || 0))
  }
  value = Math.max(0, value)
  return `${Math.floor(value / 60000)}:${String(Math.floor(value / 1000) % 60).padStart(2, '0')}${value < 10000 ? `.${Math.floor(value / 100) % 10}` : ''}`
}
function timeControl(control?: TimeControl): string {
  if (!control) return '—'
  if (control.category === 'increment') return `${control.initial_ms / 1000}+${control.increment_ms / 1000}`
  if (control.category === 'movetime') return `${control.move_time_ms / 1000}s/move`
  if (control.category === 'movenodes') return `${control.nodes.toLocaleString()} nodes`
  return `${control.moves_to_go}/${control.initial_ms / 60000}`
}
async function choose(id: string | number, tournamentId?: string | number): Promise<void> {
  const request = ++selection
  selecting.value = true
  try {
    const selected = [...(channel.value?.games || []), ...(channel.value?.recent || [])].find(game => game.id === id)
    const value = await api.get<Playback>(`/api/tv/${encodeURIComponent(slug.value)}/games/${id}`, { signal: controller.signal, query: { tournament_id: tournamentId ?? selected?.tournament_id ?? playback.value?.game.tournament_id } })
    if (request !== selection) return
    playback.value = value
    elapsed.value = 0
    finishAt = 0
    paused.value = false
    watched.add(String(id))
    error.value = ''
  } catch (reason) {
    if (!controller.signal.aborted && request === selection) error.value = 'Game unavailable'
  } finally {
    if (request === selection) selecting.value = false
  }
}
async function nextGame(): Promise<void> {
  if (selecting.value) return
  const pair = playback.value?.pair_id
  if (paired.value && pair && !watched.has(String(pair))) return choose(pair, playback.value?.game.tournament_id)
  const next = candidates.value[0]
  if (next) await choose(next.id)
}
async function refresh(): Promise<void> {
  if (polling) return
  polling = true
  const signal = controller.signal
  const currentSlug = slug.value
  const request = selection
  try {
    if (!currentSlug) {
      const value = await api.get<{ engines: typeof channels.value; source?: string }>('/api/tv', { signal })
      if (!signal.aborted) { channels.value = value.engines; source.value = value.source || '' }
    } else {
      const value = await api.get<Channel>(`/api/tv/${encodeURIComponent(currentSlug)}`, { signal, query: { tournament_id: playback.value?.game.tournament_id } })
      if (signal.aborted) return
      channel.value = value
      source.value = value.source || ''
      if (!playback.value) await nextGame()
      else if (!done.value && !selecting.value) {
        const id = playback.value.game.id
        const detail = await api.get<Playback>(`/api/tv/${encodeURIComponent(currentSlug)}/games/${id}`, { signal, query: { tournament_id: playback.value.game.tournament_id } })
        if (!signal.aborted && request === selection && playback.value?.game.id === id) playback.value = detail
      }
    }
    if (!signal.aborted) { connected.value = true; error.value = '' }
  } catch {
    if (!signal.aborted) { connected.value = false; error.value = 'Connection interrupted' }
  } finally {
    if (!signal.aborted) loading.value = false
    polling = false
  }
}
function seek(value: number): void {
  elapsed.value = value <= 0 ? 0 : timings.value[value - 1] || 0
  paused.value = true
  finishAt = 0
}
async function fullscreen(): Promise<void> {
  try {
    if (document.fullscreenElement) await document.exitFullscreen()
    else await root.value?.requestFullscreen()
  } catch { error.value = 'Fullscreen unavailable' }
}
function keyboard(event: KeyboardEvent): void {
  if ((event.target as HTMLElement).closest('input,select,textarea,button,a') || !playback.value) return
  if (event.code === 'Space') { event.preventDefault(); paused.value = !paused.value }
  if (event.key === 'ArrowLeft') { event.preventDefault(); seek(ply.value - 1) }
  if (event.key === 'ArrowRight') { event.preventDefault(); seek(ply.value + 1) }
  if (event.key.toLowerCase() === 'f') flipped.value = !flipped.value
}
watch(slug, () => {
  controller.abort()
  controller = new AbortController()
  selection++
  selecting.value = false
  channel.value = null
  playback.value = null
  watched.clear()
  opponent.value = ''; tournament.value = ''; colour.value = ''
  elapsed.value = 0; finishAt = 0; loading.value = true
  void refresh()
})
onMounted(() => {
  void refresh()
  poll = window.setInterval(refresh, 2000)
  ticker = window.setInterval(() => {
    now.value = performance.now()
    const delta = Math.min(1000, now.value - lastTick)
    lastTick = now.value
    if (!playback.value || paused.value || selecting.value) return
    elapsed.value = done.value ? Math.min(elapsed.value + delta * speed.value, timings.value.at(-1) || 0) : elapsed.value + delta * speed.value
    if (finished.value) {
      finishAt ||= now.value
      if (now.value - finishAt > 6000) void nextGame()
    } else finishAt = 0
  }, 100)
  window.addEventListener('keydown', keyboard)
})
onBeforeUnmount(() => {
  controller.abort(); selection++
  window.clearInterval(poll); window.clearInterval(ticker)
  window.removeEventListener('keydown', keyboard)
})
</script>

<template>
  <div ref="root" class="tv" :class="{ 'tv--channel': slug }">
    <header class="tv-heading">
      <div class="tv-title"><RouterLink v-if="slug" to="/tv" aria-label="All TV engines">TV</RouterLink><span v-if="source === 'production'" class="source-badge">Production</span><h1>{{ slug ? channel?.name || 'TV' : 'TV' }}</h1><span class="live-indicator" :class="{ offline: !connected }">{{ connected ? `${slug ? channel?.games.length || 0 : channels.length} ${slug ? 'live games' : 'engines live'}` : 'Reconnecting' }}</span></div>
      <input v-if="!slug" v-model="search" type="search" placeholder="Find engine" aria-label="Find engine" />
      <div v-else class="heading-actions"><button :aria-pressed="spoilerFree" @click="spoilerFree = !spoilerFree">{{ spoilerFree ? 'Spoilers hidden' : 'Spoilers shown' }}</button><button title="Fullscreen" @click="fullscreen">Fullscreen</button></div>
    </header>
    <div v-if="error" class="tv-error" role="status">{{ error }} <button @click="refresh">Retry</button></div>
    <p v-if="loading" class="tv-empty">Loading…</p>
    <template v-else-if="!slug">
      <div class="channel-grid">
        <RouterLink v-for="(item, index) in directory" :key="item.slug" :to="`/tv/${item.slug}`" class="channel-card">
          <span class="channel-number">{{ String(index + 1).padStart(2, '0') }}</span><span class="channel-name">{{ item.name }}</span><span class="channel-count"><i />{{ item.live }} live</span><span class="channel-play" aria-hidden="true">↗</span>
        </RouterLink>
      </div>
      <p v-if="!directory.length" class="tv-empty">{{ search ? 'No matching engines' : 'No live engines' }}</p>
    </template>
    <div v-else-if="channel" class="tv-layout">
      <main class="tv-stage">
        <div class="tv-filters">
          <span>Prefer</span>
          <select v-model="opponent" aria-label="Preferred opponent"><option value="">Any opponent</option><option v-for="name in opponents" :key="name">{{ name }}</option></select>
          <select v-model="tournament" aria-label="Preferred tournament"><option value="">Any tournament</option><option v-for="item in channel.tournaments" :key="item.id" :value="String(item.id)">{{ item.name }}</option></select>
          <select v-model="colour" aria-label="Preferred colour"><option value="">Either colour</option><option value="white">White</option><option value="black">Black</option></select>
          <button :aria-pressed="paired" title="Play both halves from the opening at recorded move timings" @click="paired = !paired">Both halves {{ paired ? 'on' : 'off' }}</button>
        </div>
        <section v-if="playback" class="spotlight" :aria-busy="selecting">
          <div class="game-caption"><a :href="gameLink(playback.game.tournament_id, playback.game.id)">{{ playback.tournament }}</a><span>{{ timeControl(playback.time_control) }} · {{ playback.variant }} · #{{ playback.game.id }}</span><b :class="{ 'is-live': caughtUp && !paused }">{{ status }}</b></div>
          <div class="focus-layout">
            <div class="focus-board">
              <div class="board-with-eval">
                <div class="eval-rail" :title="evaluation(currentMove, currentMove && currentMove.ply % 2 ? 1 : -1)" aria-label="White evaluation"><div :style="{ height: `${orientation === 'white' ? barHeight(focusedCp) : 100 - barHeight(focusedCp)}%` }" /></div>
                <ChessBoard :key="playback.game.id" :fen="playback.opening?.fen || 'startpos'" :variant="playback.variant" :moves="visibleMoves.map(move => move.uci)" :san-moves="visibleMoves.map(move => move.san || move.uci)" :recorded-positions="visibleMoves.map(move => move.position_fen)" :orientation="orientation" :controls="false" :finished="finished" :label="`${playback.game.white_name} versus ${playback.game.black_name}`" />
              </div>
              <div class="transport"><button title="Restart from opening" @click="elapsed = 0; paused = false; finishAt = 0">↺</button><button title="Previous move (Left arrow)" @click="seek(ply - 1)">‹</button><button class="play-button" title="Play / pause (Space)" :aria-label="paused ? 'Play' : 'Pause'" @click="paused = !paused">{{ paused ? '▶' : 'Ⅱ' }}</button><button title="Next move (Right arrow)" @click="seek(ply + 1)">›</button><select v-model.number="speed" aria-label="Playback speed"><option :value="1">1×</option><option :value="2">2×</option><option :value="4">4×</option><option :value="8">8×</option></select><span>{{ Math.ceil((currentMove?.ply || 0) / 2) }}{{ currentMove?.ply && currentMove.ply % 2 === 0 ? '…' : '.' }} {{ currentMove?.san || '' }}</span><button title="Flip board (F)" @click="flipped = !flipped">Flip</button><button :disabled="selecting || (!candidates.length && !(paired && playback.pair_id && !watched.has(String(playback.pair_id))))" @click="nextGame">Next</button></div>
              <input class="timeline" type="range" min="0" :max="playback.moves.length" :value="ply" aria-label="Move timeline" @input="seek(Number(($event.target as HTMLInputElement).value))" />
              <div class="opening-caption"><span>{{ playback.opening?.name || 'Start position' }}</span><button v-if="playback.pair_id" :disabled="selecting" @click="choose(playback.pair_id)">Other half ↗</button></div>
            </div>
            <div class="engine-cards">
              <article v-for="side in (['white', 'black'] as const)" :key="side" class="engine-card" :class="{ 'engine-card--hero': isHero(playback.game[`${side}_engine_id`]) }">
                <header><span class="piece-dot" :class="side" /><span>{{ side === 'white' ? 'White' : 'Black' }}</span><b>{{ clock(side) }}</b></header>
                <h2>{{ playback.game[`${side}_name`] }}</h2>
                <strong class="engine-eval">{{ evaluation(lastFor(side), side === 'white' ? 1 : -1) }}</strong>
                <dl><div><dt>Depth</dt><dd>{{ lastFor(side)?.depth ?? '—' }}</dd></div><div><dt>NPS</dt><dd>{{ lastFor(side)?.nps?.toLocaleString() ?? '—' }}</dd></div><div><dt>Nodes</dt><dd>{{ lastFor(side)?.nodes?.toLocaleString() ?? '—' }}</dd></div></dl>
                <p v-if="lastFor(side)?.pv_san" class="pv" :title="lastFor(side)?.pv_san || ''">{{ lastFor(side)?.pv_san }}</p>
              </article>
              <div v-if="finished" class="result-card"><strong>{{ playback.game.result || playback.game.status }}</strong><span>{{ playback.game.termination }}</span></div>
            </div>
          </div>
        </section>
        <p v-else class="tv-empty">Waiting for a live game</p>
        <section class="multiview"><header><h2>Live boards <span>{{ channel.games.length }}</span></h2><span v-if="spoilerFree">Positions hidden</span></header>
          <div class="mini-grid"><button v-for="game in channel.games" :key="game.id" class="mini-game" :class="{ selected: game.id === playback?.game.id }" :aria-label="`Watch ${game.white_name} versus ${game.black_name} from the opening`" @click="choose(game.id)">
            <div class="mini-heading"><strong>{{ opponentName(game) }}</strong><span>{{ heroSide(game) === 'white' ? '○' : '●' }} · {{ game.ply ? Math.ceil(game.ply / 2) : '—' }}</span></div>
            <div v-if="!spoilerFree" class="mini-position"><ChessBoard :fen="game.fen" :variant="game.variant" :orientation="heroSide(game)" :last-move="game.last_move || ''" :controls="false" :coordinates="false" compact /><div class="mini-eval"><span :style="{ width: `${barHeight(miniCp(game))}%` }" /></div></div>
            <div v-else class="mini-concealed"><span>▶</span><small>From opening</small></div>
            <footer><span>#{{ game.id }}</span><span v-if="!spoilerFree">{{ evaluation(game.evaluations?.[game.ply % 2 ? 'white' : 'black'], game.ply % 2 ? 1 : -1) }}</span><span v-else>Live</span></footer>
          </button></div>
          <p v-if="!channel.games.length" class="tv-empty">No active games</p>
        </section>
      </main>
      <aside class="tv-dashboard" aria-label="Engine performance">
        <section v-if="visibleMoves.length" class="stat-card"><header><h2>Evaluation</h2><span>White perspective</span></header><svg viewBox="0 0 260 80" class="eval-graph" role="img" aria-label="Evaluation over watched moves"><path d="M0,40H260" class="graph-zero" /><path :d="graph" class="graph-line" /></svg></section>
        <section class="stat-card score-card"><header><h2>Current tournaments</h2><span>{{ channel.tournaments.length }}</span></header><div class="score-number">{{ score }}<small v-if="played">%</small></div><div class="score-label">Score · {{ played.toLocaleString() }} games</div><div class="wdl-bar"><span :style="{ flex: totals.win }" /><span :style="{ flex: totals.draw }" /><span :style="{ flex: totals.loss }" /></div><div class="wdl"><div><b>{{ totals.win }}</b><span>Wins</span></div><div><b>{{ totals.draw }}</b><span>Draws</span></div><div><b>{{ totals.loss }}</b><span>Losses</span></div></div></section>
        <section v-if="source !== 'production'" class="stat-card"><header><h2>By colour</h2></header><div v-for="side in (['white', 'black'] as const)" :key="side" class="colour-stat"><span class="piece-dot" :class="side" /><b>{{ side === 'white' ? 'White' : 'Black' }}</b><span>{{ channel.scores.filter(row => row.side === side && row.result === 'win').reduce((sum, row) => sum + row.count, 0) }} / {{ channel.scores.filter(row => row.side === side && row.result === 'draw').reduce((sum, row) => sum + row.count, 0) }} / {{ channel.scores.filter(row => row.side === side && row.result === 'loss').reduce((sum, row) => sum + row.count, 0) }}</span></div></section>
        <section class="stat-card"><header><h2>Opponents</h2><span>W / D / L</span></header><div v-for="row in matchups" :key="row.name" class="matchup"><span>{{ row.name }}</span><b>{{ row.win }} / {{ row.draw }} / {{ row.loss }}</b></div><p v-if="!matchups.length">No results yet</p></section>
        <section class="stat-card"><header><h2>On air</h2></header><a v-for="item in channel.tournaments" :key="item.id" class="on-air" :href="gameLink(item.id)"><strong>{{ item.name }}</strong><span>{{ timeControl(item.time_control) }} · {{ channel.games.filter(game => Number(game.tournament_id) === item.id).length }} live</span></a></section>
        <section v-if="!spoilerFree && channel.recent.length" class="stat-card"><header><h2>Latest results</h2></header><button v-for="game in channel.recent" :key="game.id" class="recent-result" @click="choose(game.id)"><span>{{ opponentName(game) }}</span><b>{{ game.result }}</b></button></section>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.tv { max-width: 1800px; margin: 0 auto; padding: 28px clamp(16px, 3vw, 48px); color: var(--color-text); background: var(--color-bg); min-height: calc(100dvh - 80px); }
.tv:fullscreen { overflow: auto; max-width: none; }
.tv-heading, .tv-title, .heading-actions, .tv-filters, .game-caption, .transport, .opening-caption, .mini-heading, .mini-game footer, .stat-card header, .multiview > header { display: flex; align-items: center; gap: 12px; }
.tv-heading { justify-content: space-between; margin-bottom: 24px; flex-wrap: wrap; }
.tv-title h1 { font-size: 27px; margin: 0; letter-spacing: -.8px; }
.tv-title > a { border: 1px solid var(--color-border); padding: 5px 8px; border-radius: 5px; font-weight: 800; text-decoration: none; }
.live-indicator { color: var(--color-success); font-size: 12px; font-weight: 600; }
.live-indicator::before, .channel-count i { content: ''; display: inline-block; width: 6px; height: 6px; border-radius: 50%; background: currentColor; margin-right: 6px; }
.source-badge { font-size: 10px; padding: 4px 7px; border: 1px solid var(--color-border); border-radius: 4px; color: var(--color-text-muted); }
.offline { color: var(--color-warning); }
button, select, input[type=search] { border: 1px solid var(--color-border); background: var(--color-surface); color: var(--color-text); border-radius: 6px; padding: 8px 10px; font: inherit; font-size: 12px; }
button { cursor: pointer; }
button:hover, button[aria-pressed=true] { background: var(--color-accent-soft); border-color: var(--color-accent); }
button:disabled { opacity: .45; cursor: default; }
button:focus-visible, a:focus-visible, select:focus-visible, input:focus-visible { outline: 2px solid var(--color-focus); outline-offset: 3px; }
.channel-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 16px; }
.channel-card { display: grid; grid-template-columns: 1fr auto; gap: 26px 12px; padding: 26px; border: 1px solid var(--color-border); border-radius: 12px; background: var(--color-surface); text-decoration: none; color: inherit; transition: border-color .15s, transform .15s; }
.channel-card:hover { border-color: var(--color-accent); transform: translateY(-2px); }
.channel-number { font-family: var(--font-mono); color: var(--color-text-faint); font-size: 12px; grid-column: 1 / -1; }
.channel-name { font-size: 25px; font-weight: 700; letter-spacing: -.7px; grid-column: 1 / -1; }
.channel-count { font-size: 12px; color: var(--color-success); align-self: center; }
.channel-play { font-size: 22px; }
.tv-layout { display: grid; grid-template-columns: minmax(0, 1fr) 300px; gap: 24px; align-items: start; }
.tv-stage { min-width: 0; }
.tv-filters { flex-wrap: wrap; margin-bottom: 16px; gap: 8px; }
.tv-filters > span { font-size: 11px; color: var(--color-text-muted); margin-right: 4px; }
.tv-filters select { max-width: 230px; min-width: 0; }
.tv-filters button { margin-left: auto; }
.spotlight { padding: 16px; border-radius: 12px; background: var(--color-surface); border: 1px solid var(--color-border); }
.game-caption { margin-bottom: 14px; font-size: 11px; flex-wrap: wrap; color: var(--color-text-muted); }
.game-caption a { color: inherit; text-decoration: none; max-width: 55%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.game-caption b { margin-left: auto; padding: 4px 7px; background: var(--color-surface-sunken); border-radius: 4px; color: var(--color-text); }
.game-caption .is-live { color: var(--color-success); background: var(--color-success-soft); }
.focus-layout { display: grid; grid-template-columns: minmax(0, 1fr) 210px; gap: 18px; }
.focus-board { min-width: 0; }
.board-with-eval { display: grid; grid-template-columns: 7px minmax(0, 1fr); gap: 8px; }
.eval-rail { background: #252932; border-radius: 3px; overflow: hidden; display: flex; flex-direction: column; justify-content: flex-end; border: 1px solid #737986; }
.eval-rail > div { background: #f5f5ef; transition: height .4s; }
.transport { gap: 5px; margin-top: 12px; }
.transport button { min-width: 31px; }
.transport .play-button { background: var(--color-text); color: var(--color-surface); }
.transport > span { flex: 1; text-align: center; font-size: 12px; font-family: var(--font-mono); white-space: nowrap; }
.timeline { width: 100%; accent-color: var(--color-accent); margin: 12px 0 4px; height: 5px; }
.opening-caption { justify-content: space-between; font-size: 11px; color: var(--color-text-muted); min-height: 33px; }
.opening-caption > span { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.opening-caption button { white-space: nowrap; border: 0; padding-right: 0; }
.engine-cards { display: flex; flex-direction: column; gap: 12px; min-width: 0; }
.engine-card { padding: 16px; border: 1px solid var(--color-border); border-radius: 8px; background: var(--color-bg); min-width: 0; }
.engine-card--hero { border-top: 3px solid var(--color-accent); }
.engine-card header { display: flex; align-items: center; gap: 6px; font-size: 10px; color: var(--color-text-muted); }
.engine-card header b { margin-left: auto; font-family: var(--font-mono); font-size: 18px; color: var(--color-text); font-variant-numeric: tabular-nums; }
.piece-dot { display: inline-block; width: 9px; height: 9px; border: 1px solid #8a8d93; border-radius: 50%; flex-shrink: 0; }
.piece-dot.white { background: #faf9f4; }.piece-dot.black { background: #242831; }
.engine-card h2 { font-size: 15px; line-height: 1.4; margin: 17px 0 9px; overflow-wrap: anywhere; }
.engine-eval { font-family: var(--font-mono); font-size: 28px; font-weight: 500; }
.engine-card dl { margin: 16px 0 0; display: grid; gap: 7px; font-size: 11px; }
.engine-card dl > div { display: flex; justify-content: space-between; gap: 8px; }
dt { color: var(--color-text-muted); } dd { margin: 0; font-variant-numeric: tabular-nums; }
.pv { font-size: 11px; line-height: 1.7; color: var(--color-text-muted); display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; margin-bottom: 0; }
.result-card { padding: 15px; display: grid; gap: 7px; text-align: center; background: var(--color-accent-soft); border-radius: 8px; }
.result-card strong { font-size: 23px; }.result-card span { font-size: 11px; }
.multiview { margin-top: 26px; }
.multiview > header { justify-content: space-between; margin-bottom: 14px; }
.multiview h2 { font-size: 14px; margin: 0; }.multiview h2 span { margin-left: 7px; color: var(--color-text-muted); font-weight: 400; }
.multiview > header > span { font-size: 11px; color: var(--color-text-muted); }
.mini-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(170px, 1fr)); gap: 12px; }
.mini-game { text-align: left; padding: 10px; border-radius: 8px; overflow: hidden; min-width: 0; }
.mini-game.selected { border-color: var(--color-accent); box-shadow: 0 0 0 1px var(--color-accent); }
.mini-heading { justify-content: space-between; font-size: 11px; margin-bottom: 9px; }
.mini-heading strong { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }.mini-heading > span { white-space: nowrap; color: var(--color-text-muted); }
.mini-position { pointer-events: none; }.mini-eval { height: 4px; background: #242831; border: 1px solid #8a8d93; margin-top: 5px; border-radius: 2px; overflow: hidden; }.mini-eval span { display: block; height: 100%; background: #f5f5ef; transition: width .4s; }
.mini-game footer { justify-content: space-between; margin-top: 8px; font-size: 10px; color: var(--color-text-muted); }
.mini-concealed { display: grid; place-content: center; text-align: center; gap: 8px; min-height: 80px; background: var(--color-surface-sunken); color: var(--color-text-muted); border-radius: 4px; }.mini-concealed small { font-size: 10px; }
.tv-dashboard { display: grid; gap: 16px; }.stat-card { background: var(--color-surface); border: 1px solid var(--color-border); border-radius: 10px; padding: 18px; overflow: hidden; }
.eval-graph { width: 100%; display: block; }.graph-zero { stroke: var(--color-border); stroke-dasharray: 3 4; }.graph-line { stroke: var(--color-accent); stroke-width: 2; fill: none; stroke-linejoin: round; }
.stat-card header { justify-content: space-between; margin-bottom: 18px; }.stat-card h2 { font-size: 12px; margin: 0; font-weight: 650; }.stat-card header > span { font-size: 10px; color: var(--color-text-muted); }
.score-number { font-size: 54px; line-height: 1; letter-spacing: -3px; font-weight: 650; }.score-number small { font-size: 22px; margin-left: 4px; letter-spacing: -1px; color: var(--color-text-muted); }.score-label { font-size: 11px; color: var(--color-text-muted); margin-top: 10px; }
.wdl-bar { display: flex; height: 5px; gap: 2px; margin: 23px 0 14px; border-radius: 3px; overflow: hidden; background: var(--color-border); }.wdl-bar span:nth-child(1) { background: var(--color-success); }.wdl-bar span:nth-child(2) { background: #8a94a5; }.wdl-bar span:nth-child(3) { background: var(--color-danger); }
.wdl { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }.wdl > div { display: grid; gap: 4px; }.wdl b { font-size: 19px; font-variant-numeric: tabular-nums; }.wdl span { font-size: 10px; color: var(--color-text-muted); }
.colour-stat { display: flex; align-items: center; gap: 8px; font-size: 11px; padding: 9px 0; }.colour-stat > span:last-child { margin-left: auto; font-family: var(--font-mono); font-size: 10px; }
.matchup, .recent-result { display: flex; justify-content: space-between; align-items: center; gap: 10px; padding: 10px 0; border-bottom: 1px solid var(--color-border); font-size: 11px; }.matchup b { white-space: nowrap; font-family: var(--font-mono); font-size: 10px; font-weight: 400; }.matchup:last-child { border: 0; }
.on-air { display: grid; gap: 6px; text-decoration: none; color: inherit; margin: 15px 0 0; font-size: 11px; }.on-air span { color: var(--color-text-muted); font-size: 10px; }
.recent-result { width: 100%; border: 0; border-radius: 0; text-align: left; }.recent-result b { white-space: nowrap; }
.tv-empty { padding: 70px 20px; text-align: center; color: var(--color-text-muted); font-size: 14px; }.tv-error { padding: 12px; margin-bottom: 16px; background: var(--color-warning-soft); color: var(--color-warning); border-radius: 8px; font-size: 12px; }
@media (min-width: 1500px) { .focus-layout { grid-template-columns: minmax(0, 1fr) 240px; }.engine-card { padding: 22px; }.engine-card h2 { font-size: 18px; }.engine-card header b { font-size: 22px; } }
@media (max-width: 1150px) { .tv-layout { grid-template-columns: minmax(0, 1fr) 250px; gap: 16px; }.focus-layout { grid-template-columns: minmax(0, 1fr); }.engine-cards { display: grid; grid-template-columns: 1fr 1fr; }.engine-card { padding: 12px; }.engine-card h2 { margin: 10px 0 5px; }.engine-card dl { grid-template-columns: 1fr 1fr; }.engine-card dl > div { display: grid; gap: 3px; }.pv { -webkit-line-clamp: 2; }.result-card { grid-column: 1 / -1; }.tv { padding: 20px; } }
@media (max-width: 800px) { .tv-layout { grid-template-columns: minmax(0, 1fr); }.tv-dashboard { grid-template-columns: repeat(2, minmax(0, 1fr)); }.tv-title { flex-wrap: wrap; }.tv-heading { gap: 14px; }.heading-actions { margin-left: auto; }.tv-filters select { flex: 1; max-width: none; }.tv-filters button { margin-left: 0; }.spotlight { padding: 10px; }.mini-grid { grid-template-columns: repeat(auto-fill, minmax(145px, 1fr)); } }
@media (max-width: 450px) { .tv { padding: 14px 10px; }.tv-title h1 { font-size: 22px; }.live-indicator { font-size: 10px; }.transport { gap: 3px; }.transport button, .transport select { padding: 7px; min-width: 26px; }.transport > span { font-size: 10px; }.tv-dashboard { grid-template-columns: minmax(0, 1fr); }.game-caption a { max-width: 100%; }.engine-card header b { font-size: 16px; } }
@media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
</style>
