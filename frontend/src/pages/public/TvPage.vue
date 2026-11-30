<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { api } from '@/api/client'
import ChessViewer from '@/components/chess/ChessViewer.vue'
import MoveList from '@/components/chess/MoveList.vue'
import EvaluationGraph from '@/components/chess/EvaluationGraph.vue'
import EnginePanel from '@/components/public/EnginePanel.vue'
import TournamentCrossTable from '@/components/public/TournamentCrossTable.vue'
import { buildPositions, positionFen, type Color, type Variant } from '@/components/chess/chess'
import type { CrossTableGame, EngineAnalysis, GameRecord, MoveRecord, OpeningRecord, TimeControl } from '@/components/public/types'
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
const spoilerFree = ref(false)
const elapsed = ref(0)
const error = ref('')
const selectionError = ref('')
const selectingPair = ref(false)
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
const orientation = ref<Color>('white')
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
const opening = computed(() => playback.value?.opening || { name: 'Start position', fen: 'startpos' })
const graphStartPly = computed(() => {
  const fields = opening.value.fen === 'startpos' ? [] : opening.value.fen.split(/\s+/)
  return Math.max(0, (Number(fields[5] || 1) - 1) * 2 + (fields[1] === 'b' ? 1 : 0))
})
const moveSide = (index: number): Color => (graphStartPly.value + index) % 2 ? 'black' : 'white'
const lastIndex = (side: Color) => {
  const index = visibleMoves.value.length - 1
  return index < 0 ? -1 : moveSide(index) === side ? index : index - 1
}
const lastFor = (side: Color) => visibleMoves.value[lastIndex(side)]
const positions = computed(() => buildPositions(opening.value.fen, visibleMoves.value.map(move => move.uci), playback.value?.variant, visibleMoves.value.map(move => move.position_fen)))
const currentPositionFen = ref('startpos')
function analysisFor(side: Color): EngineAnalysis {
  const index = lastIndex(side)
  const move = visibleMoves.value[index]
  if (!move) return {}
  const value = move.eval_mate != null ? `#${move.eval_mate}` : move.eval_cp != null ? `${move.eval_cp >= 0 ? '+' : ''}${(move.eval_cp / 100).toFixed(2)}` : '—'
  return { ...move, eval: value, root_fen: positions.value[index] ? positionFen(positions.value[index]!) : currentPositionFen.value }
}
const graphTeams = computed(() => [{ members: (['white', 'black'] as const).map((side, index) => ({
  id: index, engine_id: index, name: playback.value?.game[`${side}_name`] || side, color: side === 'white' ? '#fff' : '#000',
})) }])
const graphSearches = computed(() => visibleMoves.value.map((move, index) => ({
  ply: graphStartPly.value + index + 1, engine_id: moveSide(index) === 'white' ? 0 : 1, side: moveSide(index), analysis: move,
})))
const arenaElement = ref<HTMLElement | null>(null)
const boardColumnElement = ref<HTMLElement | null>(null)
let arenaFitFrame: number | undefined
function scheduleArenaFit(): void {
  if (arenaFitFrame !== undefined) window.cancelAnimationFrame(arenaFitFrame)
  arenaFitFrame = window.requestAnimationFrame(() => { arenaFitFrame = undefined; void fitArenaToViewport() })
}
async function fitArenaToViewport(): Promise<void> {
  await nextTick()
  const arena = arenaElement.value
  const column = boardColumnElement.value
  const viewer = column?.querySelector<HTMLElement>('.viewer-shell')
  const board = viewer?.querySelector<HTMLElement>('.board-mount')
  if (!arena || !viewer || !board) return
  const viewportHeight = window.visualViewport?.height ?? window.innerHeight
  const top = arena.getBoundingClientRect().top + (document.fullscreenElement ? 0 : window.scrollY)
  const availableHeight = Math.floor(viewportHeight - top - 8)
  if (availableHeight <= 0) return
  const rootFontSize = Number.parseFloat(getComputedStyle(document.documentElement).fontSize) || 16
  const style = getComputedStyle(arena)
  const gap = Number.parseFloat(style.columnGap) || 12
  const aspect = Number.parseFloat(style.getPropertyValue('--arena-board-aspect')) || 1
  const stacked = window.matchMedia('(max-width: 58rem)').matches
  const twoColumns = window.matchMedia('(max-width: 96rem)').matches
  const widthLimit = stacked ? arena.clientWidth : twoColumns ? arena.clientWidth - 25 * rootFontSize - gap : arena.clientWidth - (22 + (Number.parseFloat(style.getPropertyValue('--arena-activity-rem')) || 28)) * rootFontSize - 2 * gap
  const fit = () => {
    const chrome = Math.max(0, viewer.getBoundingClientRect().height - board.getBoundingClientRect().height)
    return Math.max(180, Math.min(42 * rootFontSize * Math.max(1, aspect), widthLimit, (availableHeight - chrome) * aspect))
  }
  arena.style.setProperty('--arena-content-height', `${availableHeight}px`)
  arena.style.setProperty('--arena-board-size', `${fit()}px`)
  arena.style.setProperty('--arena-board-size', `${fit()}px`)
}
watch([arenaElement, boardColumnElement, () => playback.value?.game.id], scheduleArenaFit, { flush: 'post' })
function clock(side: Color): string {
  const control = playback.value?.time_control
  let value = lastFor(side)?.clock_after_ms ?? (control && 'initial_ms' in control ? control.initial_ms : null)
  if (value == null) return '—'
  const next = playback.value?.moves[ply.value]
  if (!finished.value && next && moveSide(ply.value) === side) {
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
  selectingPair.value = id === playback.value?.pair_id
  selecting.value = true
  selectionError.value = ''
  try {
    const selected = [...(channel.value?.games || []), ...(channel.value?.recent || [])].find(game => game.id === id)
    const value = await api.get<Playback>(`/api/tv/${encodeURIComponent(slug.value)}/games/${id}`, { signal: controller.signal, query: { tournament_id: tournamentId ?? selected?.tournament_id ?? playback.value?.game.tournament_id } })
    if (request !== selection) return
    playback.value = value
    elapsed.value = 0
    orientation.value = 'white'
    finishAt = 0
    paused.value = false
    watched.add(String(id))
    error.value = ''
  } catch (reason) {
    if (!controller.signal.aborted && request === selection) selectionError.value = 'Game unavailable'
  } finally {
    if (request === selection) { selecting.value = false; selectingPair.value = false }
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
}
watch(slug, () => {
  controller.abort()
  controller = new AbortController()
  selection++
  selecting.value = false
  selectingPair.value = false
  selectionError.value = ''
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
  window.addEventListener('resize', scheduleArenaFit)
  window.visualViewport?.addEventListener('resize', scheduleArenaFit)
  document.addEventListener('fullscreenchange', scheduleArenaFit)
})
onBeforeUnmount(() => {
  controller.abort(); selection++
  window.clearInterval(poll); window.clearInterval(ticker)
  window.removeEventListener('keydown', keyboard)
  window.removeEventListener('resize', scheduleArenaFit)
  window.visualViewport?.removeEventListener('resize', scheduleArenaFit)
  document.removeEventListener('fullscreenchange', scheduleArenaFit)
  if (arenaFitFrame !== undefined) window.cancelAnimationFrame(arenaFitFrame)
})
</script>

<template>
  <div ref="root" class="page-container tournament-page tv-page">
    <header class="tournament-heading">
      <div class="tournament-heading__title">
        <h1><RouterLink v-if="slug" to="/tv" class="tv-back">TV</RouterLink><span class="tournament-heading__name">{{ slug ? channel?.name || 'TV' : 'TV' }}</span></h1>
        <div class="tournament-heading__meta"><span v-if="source === 'production'">Production</span><span class="live-indicator">{{ connected ? `${slug ? channel?.games.length || 0 : channels.length} ${slug ? 'live games' : 'engines live'}` : 'Reconnecting' }}</span><a v-if="playback" :href="gameLink(playback.game.tournament_id, playback.game.id)">{{ playback.tournament }} · {{ timeControl(playback.time_control) }} · #{{ playback.game.id }}</a></div>
      </div>
      <div v-if="slug" class="tournament-heading__controls tv-controls">
        <button :aria-pressed="spoilerFree" @click="spoilerFree = !spoilerFree">{{ spoilerFree ? 'Spoilers hidden' : 'Spoilers shown' }}</button>
        <button @click="fullscreen">Fullscreen</button>
      </div>
      <input v-else v-model="search" type="search" placeholder="Find engine" aria-label="Find engine" />
    </header>
    <div v-if="error" class="inline-error" role="status">{{ error }} <button @click="refresh">Retry</button></div>
    <div v-if="selectionError" class="inline-error" role="alert">{{ selectionError }}</div>
    <p v-if="loading" class="tv-empty">Loading…</p>
    <template v-else-if="!slug">
      <div class="channel-grid"><RouterLink v-for="item in directory" :key="item.slug" :to="`/tv/${item.slug}`" class="channel-card"><strong>{{ item.name }}</strong><span>{{ item.live }} live ↗</span></RouterLink></div>
      <p v-if="!directory.length" class="tv-empty">{{ search ? 'No matching engines' : 'No live engines' }}</p>
    </template>
    <template v-else-if="channel">
      <div class="tv-toolbar">
        <div class="tournament-heading__pickers">
          <label class="game-picker"><span>Prefer opponent</span><select v-model="opponent"><option value="">Any opponent</option><option v-for="name in opponents" :key="name">{{ name }}</option></select></label>
          <label class="game-picker"><span>Prefer tournament</span><select v-model="tournament"><option value="">Any tournament</option><option v-for="item in channel.tournaments" :key="item.id" :value="String(item.id)">{{ item.name }}</option></select></label>
          <label class="game-picker tv-colour"><span>Prefer colour</span><select v-model="colour"><option value="">Either colour</option><option value="white">White</option><option value="black">Black</option></select></label>
        </div>
        <div class="tv-controls">
          <span class="playback-state" role="status">{{ selecting ? 'Loading…' : status }}<template v-if="playback?.game.game_number"> · Half {{ playback.game.game_number % 2 ? 1 : 2 }}</template></span>
          <button :aria-pressed="paired" title="Play both halves at recorded move timings" @click="paired = !paired">Both halves</button>
          <button v-if="playback?.pair_id" :disabled="selecting" :aria-busy="selectingPair" title="Replay the paired game from its opening with colours reversed" @click="choose(playback.pair_id, playback.game.tournament_id)">{{ selectingPair ? 'Loading other half…' : 'Other half' }}</button>
          <button :disabled="!playback" :aria-label="paused ? 'Play' : 'Pause'" @click="paused = !paused">{{ paused ? 'Play' : 'Pause' }}</button>
          <select v-model.number="speed" aria-label="Playback speed"><option :value="1">1×</option><option :value="2">2×</option><option :value="4">4×</option><option :value="8">8×</option></select>
          <button :disabled="selecting || (!candidates.length && !(paired && playback?.pair_id && !watched.has(String(playback.pair_id))))" @click="nextGame">Next game</button>
        </div>
      </div>
      <section v-if="playback" ref="arenaElement" class="arena" :class="{ 'arena--tak-reserves': playback.variant === 'tak' }" :aria-busy="selecting" aria-label="TV game arena">
        <div class="engine-column">
          <EnginePanel v-for="side in (['black', 'white'] as const)" :key="side" :variant="playback.variant" :side="side" :name="playback.game[`${side}_name`] || side" :engine-id="source === 'production' ? null : playback.game[`${side}_engine_id`]" :clock="clock(side)" :analysis="analysisFor(side)" :position-fen="currentPositionFen" :active="!finished && moveSide(ply) === side" />
          <EvaluationGraph class="game-evaluation" :orientation="orientation" :searches="graphSearches" :teams="graphTeams" :selected-ply="ply" :start-ply="graphStartPly" :total-plies="visibleMoves.length" @seek="seek" />
        </div>
        <div ref="boardColumnElement" class="board-column">
          <ChessViewer :key="playback.game.id" :variant="playback.variant" :opening="opening" :moves="spoilerFree ? visibleMoves : playback.moves" :model-value="ply" :finished="finished" :label="`${playback.game.white_name} versus ${playback.game.black_name}`" @update:model-value="seek" @position="currentPositionFen = $event.fen" @orientation="orientation = $event" />
        </div>
        <aside class="activity-column" aria-label="Moves and engine performance">
          <MoveList class="arena-moves" :moves="(spoilerFree ? visibleMoves : playback.moves).map(move => move.san || move.uci)" :uci-moves="(spoilerFree ? visibleMoves : playback.moves).map(move => move.uci)" :fen="opening.fen" :variant="playback.variant" :book-plies="playback.moves.filter(move => move.is_book).length" :model-value="ply" @update:model-value="seek" />
          <div class="tv-dashboard" aria-label="Engine performance">
        <section class="stat-card score-card"><header><h2>Current tournaments</h2><span>{{ channel.tournaments.length }}</span></header><div class="score-number">{{ score }}<small v-if="played">%</small></div><div class="score-label">Score · {{ played.toLocaleString() }} games</div><div class="wdl-bar"><span :style="{ flex: totals.win }" /><span :style="{ flex: totals.draw }" /><span :style="{ flex: totals.loss }" /></div><div class="wdl"><div><b>{{ totals.win }}</b><span>Wins</span></div><div><b>{{ totals.draw }}</b><span>Draws</span></div><div><b>{{ totals.loss }}</b><span>Losses</span></div></div></section>
        <section v-if="source !== 'production'" class="stat-card"><header><h2>By colour</h2></header><div v-for="side in (['white', 'black'] as const)" :key="side" class="colour-stat"><span class="piece-dot" :class="side" /><b>{{ side === 'white' ? 'White' : 'Black' }}</b><span>{{ channel.scores.filter(row => row.side === side && row.result === 'win').reduce((sum, row) => sum + row.count, 0) }} / {{ channel.scores.filter(row => row.side === side && row.result === 'draw').reduce((sum, row) => sum + row.count, 0) }} / {{ channel.scores.filter(row => row.side === side && row.result === 'loss').reduce((sum, row) => sum + row.count, 0) }}</span></div></section>
        <section class="stat-card"><header><h2>Opponents</h2><span>W / D / L</span></header><div v-for="row in matchups" :key="row.name" class="matchup"><span>{{ row.name }}</span><b>{{ row.win }} / {{ row.draw }} / {{ row.loss }}</b></div><p v-if="!matchups.length">No results yet</p></section>
        <section class="stat-card"><header><h2>On air</h2></header><a v-for="item in channel.tournaments" :key="item.id" class="on-air" :href="gameLink(item.id)"><strong>{{ item.name }}</strong><span>{{ timeControl(item.time_control) }} · {{ channel.games.filter(game => Number(game.tournament_id) === item.id).length }} live</span></a></section>
        <section v-if="!spoilerFree && channel.recent.length" class="stat-card"><header><h2>Latest results</h2></header><button v-for="game in channel.recent" :key="game.id" class="recent-result" @click="choose(game.id)"><span>{{ opponentName(game) }}</span><b>{{ game.result }}</b></button></section>

          </div>
        </aside>
      </section>
      <p v-else class="tv-empty">Waiting for a live game</p>
      <TournamentCrossTable :games="channel.games" :engine-filter="channel.name" :stream-state="connected ? 'live' : 'reconnecting'" :select-game="game => choose(game.id, game.tournament_id)" :selected-id="playback?.game.id" :hide-positions="spoilerFree" evaluation-bars />
    </template>
  </div>
</template>

<style scoped src="@/styles/game-arena.css"></style>
<style scoped>
.tv-page:fullscreen { overflow: auto; background: var(--color-bg); }
.tv-back { padding: .25rem .4rem; border: 1px solid var(--color-border); border-radius: var(--radius-sm); font-size: .85rem; color: inherit; text-decoration: none; }
.tournament-heading__meta { font-size: .7rem; color: var(--color-text-muted); }
.tournament-heading__meta a { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.live-indicator { color: var(--color-success); white-space: nowrap; }
.tv-toolbar { display: flex; align-items: end; justify-content: space-between; gap: .6rem; flex-wrap: wrap; }
.tv-toolbar .game-picker { width: clamp(10rem, 15vw, 19rem); }
.tv-toolbar .tv-colour { width: 8rem; }
.tv-controls { display: flex; align-items: center; gap: .35rem; flex-wrap: wrap; }
.tv-controls button, .tv-controls select, .tv-toolbar select, input[type=search] { min-height: 2.35rem; padding: .4rem .65rem; border: 1px solid var(--color-border); border-radius: var(--radius-sm); background: var(--color-surface); color: var(--color-text); font: inherit; font-size: .72rem; }
.tv-controls button { cursor: pointer; }
.tv-controls button[aria-pressed=true], .tv-controls button:hover { background: var(--color-accent-soft); border-color: var(--color-accent); }
.tv-controls button:disabled { opacity: .45; cursor: default; }
.playback-state { font-size: .7rem; color: var(--color-text-muted); margin-right: .3rem; }
.tv-dashboard { display: flex; flex-direction: column; gap: .5rem; overflow-y: auto; overflow-x: hidden; scrollbar-width: thin; }
.stat-card { padding: .65rem; border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-surface); flex-shrink: 0; min-width: 0; }
.stat-card header { display: flex; align-items: center; justify-content: space-between; gap: .4rem; margin-bottom: .6rem; }
.stat-card h2 { margin: 0; font-size: .75rem; }.stat-card header > span { font-size: .6rem; color: var(--color-text-muted); }
.score-number { font-size: 2rem; line-height: 1.1; font-weight: 700; }.score-number small { font-size: 1rem; color: var(--color-text-muted); }
.score-label { margin-top: .3rem; font-size: .65rem; color: var(--color-text-muted); }
.wdl-bar { display: flex; height: 4px; gap: 2px; margin: .8rem 0 .6rem; overflow: hidden; border-radius: 2px; background: var(--color-border); }.wdl-bar span:nth-child(1) { background: var(--color-success); }.wdl-bar span:nth-child(2) { background: var(--color-text-faint); }.wdl-bar span:nth-child(3) { background: var(--color-danger); }
.wdl { display: grid; grid-template-columns: repeat(3, 1fr); gap: .4rem; }.wdl > div { display: grid; gap: .2rem; }.wdl b { font-size: .9rem; }.wdl span { font-size: .6rem; color: var(--color-text-muted); }
.matchup, .recent-result { display: flex; justify-content: space-between; gap: .5rem; padding: .45rem 0; border-bottom: 1px solid var(--color-border); font-size: .65rem; }.matchup > span, .recent-result > span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }.matchup b, .recent-result b { white-space: nowrap; font-variant-numeric: tabular-nums; font-weight: 500; }.matchup:last-child { border: 0; }
.colour-stat { display: flex; align-items: center; gap: .4rem; font-size: .65rem; padding: .4rem 0; }.colour-stat > span:last-child { margin-left: auto; }
.piece-dot { display: inline-block; width: 8px; height: 8px; border: 1px solid #8a8d93; border-radius: 50%; }.piece-dot.white { background: #faf9f4; }.piece-dot.black { background: #242831; }
.on-air { display: grid; gap: .3rem; margin-top: .6rem; font-size: .65rem; text-decoration: none; color: inherit; }.on-air span { color: var(--color-text-muted); }
.recent-result { width: 100%; border: 0; background: transparent; color: inherit; text-align: left; cursor: pointer; }.recent-result:hover { color: var(--color-accent); }
.channel-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(16rem, 1fr)); gap: .75rem; }.channel-card { display: flex; align-items: center; justify-content: space-between; gap: 1rem; padding: 1.2rem; border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-surface); color: inherit; text-decoration: none; }.channel-card:hover { border-color: var(--color-accent); }.channel-card span { color: var(--color-success); font-size: .7rem; white-space: nowrap; }
.tv-empty { padding: 3rem 1rem; text-align: center; color: var(--color-text-muted); }
@media (max-width: 58rem) { .tv-toolbar .tournament-heading__pickers { flex-wrap: wrap; }.tv-toolbar .game-picker { flex: 1; width: auto; min-width: 8rem; }.tv-toolbar > * { width: 100%; } }
</style>
