<script setup lang="ts">
import { enginePath, tournamentPath, type TournamentTab } from '@/router/publicUrls'
import { computed, nextTick, onBeforeUnmount, onBeforeUpdate, onMounted, onUpdated, ref, watch } from 'vue'
import { useRoute, useRouter, type RouteLocationRaw } from 'vue-router'

import { ApiError, api } from '@/api/client'
import { useViewerPresence } from '@/composables/useViewerPresence'
import EvaluationGraph from '@/components/chess/EvaluationGraph.vue'
import KibitzerBar from '@/components/chess/KibitzerBar.vue'
import type { KibitzerEvaluation } from '@/components/chess/kibitzer'
import { useViewerSettings } from '@/composables/useViewerSettings'
import ChessViewer from '@/components/chess/ChessViewer.vue'
import MoveList from '@/components/chess/MoveList.vue'
import { applyUci, buildPositions, parseFen, positionFen, type BoardArrow } from '@/components/chess/chess'
import { applyTakMove, buildTakPositions, parseTakPosition, takPositionText } from '@/components/chess/tak'
import ChatPanel from '@/components/public/ChatPanel.vue'
import ContentState from '@/components/public/ContentState.vue'
import EnginePanel from '@/components/public/EnginePanel.vue'
import FollowEnginePicker from '@/components/public/FollowEnginePicker.vue'
import GameTable from '@/components/public/GameTable.vue'
import SpectatorCount from '@/components/public/SpectatorCount.vue'
import StatusPill from '@/components/public/StatusPill.vue'
import StreamIndicator from '@/components/public/StreamIndicator.vue'
import TournamentCrossTable from '@/components/public/TournamentCrossTable.vue'
import TournamentScoreCrosstable from '@/components/public/TournamentScoreCrosstable.vue'
import {
  clockLabel,
  engineName,
  errorMessage,
  formatDate,
  losPercentLabel,
  moveEvaluation,
  moveNps,
  resultLabel,
  scorePercentLabel,
  statusLabel,
  timeControlLabel,
} from '@/components/public/format'
import type {
  ChatMessage,
  ChatSettings,
  ClockState,
  CrossTableGame,
  EngineAnalysis,
  GameRecord,
  Identifier,
  LiveSnapshot,
  MoveRecord,
  StreamEnvelope,
  TournamentDetailResponse,
  TournamentRatingSummary,
} from '@/components/public/types'

type ViewerMode = 'focus' | 'cross'
type StreamState = 'connecting' | 'live' | 'reconnecting' | 'closed'
type FollowState = 'off' | 'paused' | 'live' | 'preparing' | 'fallback' | 'waiting'
type GameNavigationSource = 'follow' | 'manual'

interface ClockRuntime {
  activeSide: 'white' | 'black' | null
  running: boolean
  clocksMs: Partial<Record<'white' | 'black', number | null>>
  startedAt: number
}

interface EngineInfoEvent {
  tournament_id?: Identifier
  game_id?: Identifier
  side?: 'white' | 'black'
  engine_data?: EngineAnalysis
  [key: string]: unknown
}

interface GameMoveEvent {
  game_id?: Identifier
  ply?: number
  move?: MoveRecord
  clocks_ms?: Partial<Record<'white' | 'black', number | null>>
}

interface ChatEvent {
  tournament_id?: Identifier
  message?: ChatMessage
}

interface ChatDeletedEvent {
  tournament_id?: Identifier
  message_id?: Identifier
}

interface ChatSettingsEvent {
  tournament_id?: Identifier
  settings?: ChatSettings
}

interface SpectatorEvent {
  tournament_id?: Identifier
  spectator_count?: number
}

interface ViewportPosition {
  left: number
  top: number
}

const FOLLOWED_ENGINE_STORAGE_KEY = 'cope.tournament.followedEngineId'
const route = useRoute()
const router = useRouter()
const data = ref<TournamentDetailResponse | null>(null)
const loading = ref(true)
const loadError = ref('')
const selectedPly = ref(0)
const orientation = ref<'white' | 'black'>('white')
const { kibitzerEnabled } = useViewerSettings()
const isTak = computed(() => data.value?.tournament.config?.variant === 'tak')
const supportsKibitzer = computed(() => !isTak.value && !['duck', 'duck960'].includes(data.value?.tournament.config?.variant || 'standard'))
const currentPositionFen = ref('startpos')
const currentPositionPly = ref(0)
const kibitzerHistory = ref<Record<string, Record<number, KibitzerEvaluation>>>({})
const streamState = ref<StreamState>('closed')
const rememberedFollowedEngineId = ref(readFollowedEngineId())
const multiViewEngineId = ref('')
const initialRouteGameId = String(route.params.gameId || queryValue(route.query.game_id))
const initialTournamentId = String(route.meta.publicResourceId ?? route.params.id ?? '')
const initialManualPauseGameId = readManualFollowPauseGameId(initialTournamentId)
const followManuallyPaused = ref(Boolean(
  initialRouteGameId
  && initialRouteGameId !== readAutomaticallyFollowedGameId(initialTournamentId),
))
const manualFollowPauseGameId = ref(
  initialRouteGameId === initialManualPauseGameId ? initialManualPauseGameId : '',
)
const clockLabels = ref<Record<'white' | 'black', string>>({ white: '--:--', black: '--:--' })
const clockRuntime = ref<ClockRuntime | null>(null)
const headingElement = ref<HTMLElement | null>(null)
const arenaElement = ref<HTMLElement | null>(null)
const boardColumnElement = ref<HTMLElement | null>(null)

let controller: AbortController | null = null
let ratingController: AbortController | null = null
let ratingTournamentId = ''
let ratingRequestedAt = 0
let eventSource: EventSource | null = null
let streamKey = ''
let refreshTimer: number | undefined
let clockFrame: number | undefined
let arenaFitFrame: number | undefined
let streamNeedsRefresh = false
let crossTableGameIndex = new Map<string, number>()
let pendingGameNavigationId = ''
let automaticGameNavigationId = ''
let headingResizeObserver: ResizeObserver | null = null
let viewportBeforeUpdate: ViewportPosition | null = null

const tournamentId = computed(() => String(route.meta.publicResourceId ?? route.params.id ?? ''))
const routeGameId = computed(() => String(route.params.gameId || queryValue(route.query.game_id)))
const gamePage = computed(() => Math.max(1, Number(queryValue(route.query.page)) || 1))
const gameResult = computed(() => {
  const result = queryValue(route.query.result)
  return ['draw', 'decisive', 'white-win', 'black-win'].includes(result) ? result : undefined
})
const linkedPly = computed(() => {
  const match = /^#ply-(\d+)$/.exec(route.hash)
  return match ? Number(match[1]) : undefined
})
const viewerMode = computed<ViewerMode>(() => queryValue(route.query.view) === 'cross' ? 'cross' : 'focus')
const selectedGameId = computed(() => routeGameId.value || String(data.value?.viewer_game?.id || ''))
const tournamentComplete = computed(() => ['finished', 'aborted'].includes(data.value?.tournament.status || ''))
const activeTab = computed<TournamentTab>(() => {
  const tab = String(route.params.section || queryValue(route.query.tab))
  return ['standings', 'games', 'settings'].includes(tab) ? tab as TournamentTab : 'standings'
})
const schedulePage = computed(() => Math.min(10000000, Math.max(1, Math.floor(Number(queryValue(route.query.schedule_page)) || 1))))
const requestedSchedulePage = computed(() => activeTab.value === 'games' ? schedulePage.value : undefined)
const publishedRating = computed(() => data.value?.rating_summaries?.find((summary) => summary.rows.length))
const eloHeading = computed(() => publishedRating.value ? 'Final Elo' : tournamentComplete.value ? 'Elo' : 'Provisional Elo')
const eloUnavailable = computed(() => publishedRating.value
  ? 'No published rating from this tournament'
  : 'Available after completing games against rated opponents on a matching list')
const standingRows = computed(() => {
  const summary = publishedRating.value
  const published = new Map(summary?.rows.map((row) => [String(row.engine_id), row.elo_after]))
  const standings = data.value?.standings ?? []
  return standings.map((standing, index) => {
    const final = published.get(String(standing.engine_id))
    const estimate = standing.provisional_rating
    const elo = final !== undefined
      ? { value: final, change: null, title: `Published on ${summary?.rating_list_name}` }
      : !summary && estimate ? {
          value: estimate.elo,
          change: estimate.change,
          title: `Estimated from ${estimate.games} tournament games against rated opponents on ${estimate.rating_list}`,
        } : null
    const opponent = standings[index + 1]
    const losTitle = !opponent ? 'No engine below this row' : standing.los_against_next != null
      ? `Estimated chance of being stronger than ${opponent.name}, based on the Elo fit across all completed tournament games`
      : `The tournament results do not yet support an Elo comparison against ${opponent.name}`
    return { standing, elo, los: losPercentLabel(standing.los_against_next), losTitle }
  })
})
const showElo = computed(() => Boolean(data.value?.tournament.config?.rated))
const viewerGame = computed(() => data.value?.viewer_game || null)
const viewerElos = computed(() => {
  if (!publishedRating.value) return {}
  const white = viewerGame.value?.white_engine_id
  const black = viewerGame.value?.black_engine_id
  return {
    white: standingRows.value.find(({ standing }) => sameId(standing.engine_id, white))?.elo,
    black: standingRows.value.find(({ standing }) => sameId(standing.engine_id, black))?.elo,
  }
})
const isPreparing = computed(() => viewerGame.value?.status === 'pending' || viewerGame.value?.status === 'assigned')
const viewerGames = computed(() => data.value?.active_games || [])
const participantEngines = computed(() => (data.value?.tournament.config?.participants || [])
  .map((engineId) => ({
    id: String(engineId),
    name: engineName(data.value?.engines, engineId),
  }))
  .sort((left, right) => left.name.localeCompare(right.name)))
const multiViewEngine = computed(() => participantEngines.value.find((engine) => engine.id === multiViewEngineId.value))
const crossTableGames = computed(() => {
  const games = data.value?.cross_table_games ?? []
  const engine = multiViewEngine.value
  return engine ? games.filter((game) => gameIncludesEngine(game, engine.id)) : games
})
const followedEngineId = computed({
  get: () => participantEngines.value.some((engine) => engine.id === rememberedFollowedEngineId.value)
    ? rememberedFollowedEngineId.value
    : '',
  set: rememberFollowedEngine,
})
const followState = computed<FollowState>(() => {
  if (!followedEngineId.value) return 'off'
  if (followManuallyPaused.value) return 'paused'
  const current = viewerGames.value.find((game) => sameId(game.id, selectedGameId.value))
  if (!current) return viewerGames.value.length ? 'fallback' : 'waiting'
  if (!gameIncludesEngine(current, followedEngineId.value)) return 'fallback'
  return current.status === 'live' ? 'live' : 'preparing'
})
const followStateLabel = computed(() => ({
  off: '',
  paused: manualFollowPauseGameId.value ? 'Resumes after game' : 'Paused',
  live: 'Following live',
  preparing: 'Following next',
  fallback: 'Watching fallback',
  waiting: 'Waiting for game',
})[followState.value])
const gameTotal = computed(() => data.value?.game_pagination.total || 0)
const gamePages = computed(() => data.value?.game_pagination.pages || 1)
const pickerGameId = computed(() => {
  const game = viewerGame.value
  return isActiveGame(game) ? String(game.id) : ''
})
const gamePgnDownloadUrl = computed(() => {
  const game = viewerGame.value
  return game?.status === 'finished'
    ? `/api/${isTak.value ? 'ptn' : 'pgn'}?game_id=${encodeURIComponent(String(game.id))}`
    : ''
})
const tournamentPgnDownloadUrl = computed(() => `/api/${isTak.value ? 'ptn' : 'pgn'}?tournament_id=${encodeURIComponent(tournamentId.value)}`)
const moves = computed(() => data.value?.viewer_moves || [])
const bookPlyCount = computed(() => moves.value.filter((move) => move.is_book).length)
const opening = computed(() => data.value?.opening || { name: 'Start position', fen: 'startpos' })
const preparedOpening = computed(() => ({
  ...opening.value,
  fen: opening.value.final_fen || opening.value.fen,
}))
const isLatestPly = computed(() => selectedPly.value >= moves.value.length)
const format = computed(() => {
  const value = data.value?.tournament.config?.format
  return typeof value === 'string' ? value : value?.value || ''
})
const settingsRows = computed(() => (data.value?.settings || []).map((row) => Array.isArray(row)
  ? { label: String(row[0]), value: String(row[1]) }
  : { label: String(row.label), value: String(row.value) }))
const orderedMessages = computed(() => normalizeMessages(data.value?.chat_messages || []))
const graphStartPly = computed(() => {
  const fields = opening.value.fen === 'startpos' ? [] : opening.value.fen.split(/\s+/)
  return Math.max(0, (Number(fields[5] || 1) - 1) * 2 + (fields[1] === 'b' ? 1 : 0))
})
const graphTeams = computed(() => [{ members: (['white', 'black'] as const).map((side, index) => ({
  id: index, engine_id: index, name: engineName(data.value?.engines, viewerGame.value?.[`${side}_engine_id`] ?? 0),
  color: side === 'white' ? '#fff' : '#000',
})) }])
const graphSearches = computed(() => moves.value.map((move, index) => ({
  ply: graphStartPly.value + index + 1, engine_id: moveSide(index) === 'white' ? 0 : 1, side: moveSide(index), analysis: move,
})))
const kibitzerSamples = computed(() => Object.values(kibitzerHistory.value[String(viewerGame.value?.id)] ?? {}).map(sample => ({
  ply: graphStartPly.value + sample.ply, engine_id: 2, side: sample.side,
  analysis: { eval_cp: sample.kind === 'cp' ? sample.value : null, eval_mate: sample.kind === 'mate' ? sample.value : null },
})))
function recordKibitzer(sample: KibitzerEvaluation) {
  if (!kibitzerEnabled.value || sample.gameId !== String(viewerGame.value?.id) || sample.ply < 0 || sample.ply > moves.value.length) return
  const history = kibitzerHistory.value[sample.gameId] ??= {}
  const previous = history[sample.ply]
  if (previous?.fen === sample.fen && previous.depth > sample.depth) return
  history[sample.ply] = sample
}
const whiteAnalysis = computed(() => analysisForSide('white'))
const blackAnalysis = computed(() => analysisForSide('black'))
const whiteClock = computed(() => clockForSide('white'))
const blackClock = computed(() => clockForSide('black'))
const suggestedMoves = computed<BoardArrow[]>(() => {
  if (isTak.value) return []
  const positions = buildPositions(opening.value.fen, moves.value.map((move) => move.uci), data.value?.tournament.config?.variant)
  const viewedPly = Math.max(0, Math.min(selectedPly.value, moves.value.length))
  const viewedFen = positionFen(positions[viewedPly]!)
  const sideToMove = parseFen(viewedFen).turn === 'w' ? 'white' : 'black'
  const arrows: BoardArrow[] = []
  const previousMove = viewedPly > 0 ? moves.value[viewedPly - 1] : undefined

  if (previousMove) {
    const fallbackPv = movePv(previousMove)
    const playedMove = normalizedUci(previousMove.uci)
    if (fallbackPv[0] === playedMove && fallbackPv[1]) {
      arrows.push({ move: fallbackPv[1], color: moveSide(viewedPly - 1) })
    }
  }

  const nextMove = moves.value[viewedPly]
  if (nextMove) {
    const nextPv = movePv(nextMove)
    if (nextPv[0]) arrows.push({ move: nextPv[0], color: sideToMove })
  } else if (viewerGame.value?.status === 'live') {
    const currentAnalysis = data.value?.engine_data?.[sideToMove]
    if (samePosition(currentAnalysis?.root_fen, viewedFen)) {
      const currentPv = pvMoves(currentAnalysis?.info)
      const fallbackPv = currentPv.length ? currentPv : pvMoves(currentAnalysis?.pv)
      if (fallbackPv[0]) arrows.push({ move: fallbackPv[0], color: sideToMove })
    }
  }

  return arrows
})
const headerTimeControl = computed(() => timeControlLabel(data.value?.tournament.config?.time_control))
const activeSide = computed<'white' | 'black' | null>(() => {
  if (isLatestPly.value && clockRuntime.value?.running) return clockRuntime.value.activeSide
  if (!viewerGame.value) return null
  return positionSide(currentPositionFen.value)
})

watch(tournamentId, (id) => {
  multiViewEngineId.value = ''
  const storedManualGameId = readManualFollowPauseGameId(id)
  manualFollowPauseGameId.value = routeGameId.value === storedManualGameId ? storedManualGameId : ''
  followManuallyPaused.value = Boolean(
    routeGameId.value
    && routeGameId.value !== readAutomaticallyFollowedGameId(id),
  )
})

watch(routeGameId, (gameId, previousGameId) => {
  if (gameId === previousGameId) return
  if (!gameId || gameId === automaticGameNavigationId) {
    automaticGameNavigationId = ''
    followManuallyPaused.value = false
    manualFollowPauseGameId.value = ''
    forgetManualFollowPauseGame()
    return
  }
  followManuallyPaused.value = true
  if (manualFollowPauseGameId.value !== gameId) {
    manualFollowPauseGameId.value = ''
    forgetManualFollowPauseGame()
  }
  forgetAutomaticallyFollowedGame()
})

watch(
  () => `${tournamentId.value}:${routeGameId.value}:${gamePage.value}:${gameResult.value}:${viewerMode.value}:${requestedSchedulePage.value}`,
  () => {
    if (pendingGameNavigationId && routeGameId.value === pendingGameNavigationId) pendingGameNavigationId = ''
    void loadDetail(false)
  },
  { immediate: true },
)

watch(linkedPly, (ply) => {
  if (ply !== undefined && data.value) selectedPly.value = Math.min(ply, data.value.viewer_moves.length)
})

watch(() => data.value?.tournament.name, (name) => {
  if (name) document.title = `${name} | COPE Chess`
})

watch(loadError, () => scheduleArenaFit(), { flush: 'post' })

watch(followedEngineId, () => {
  reconcileFollowedGame()
})

watch(headingElement, (next, previous) => {
  if (previous) headingResizeObserver?.unobserve(previous)
  if (next) headingResizeObserver?.observe(next)
  scheduleArenaFit()
}, { flush: 'post' })

watch([arenaElement, boardColumnElement, viewerMode, isTak], () => scheduleArenaFit(), { flush: 'post' })

onMounted(() => {
  headingResizeObserver = new ResizeObserver(scheduleArenaFit)
  if (headingElement.value) headingResizeObserver.observe(headingElement.value)
  window.addEventListener('resize', scheduleArenaFit)
  window.visualViewport?.addEventListener('resize', scheduleArenaFit)
  scheduleArenaFit()
})

onBeforeUpdate(() => {
  viewportBeforeUpdate = currentViewportPosition()
})

onUpdated(() => {
  if (!viewportBeforeUpdate) return
  restoreViewportPosition(viewportBeforeUpdate)
  viewportBeforeUpdate = null
})

onBeforeUnmount(() => {
  ratingController?.abort()
  controller?.abort()
  window.clearTimeout(refreshTimer)
  if (arenaFitFrame !== undefined) window.cancelAnimationFrame(arenaFitFrame)
  headingResizeObserver?.disconnect()
  window.removeEventListener('resize', scheduleArenaFit)
  window.visualViewport?.removeEventListener('resize', scheduleArenaFit)
  stopClock()
  closeStream()
})

function scheduleArenaFit(): void {
  if (arenaFitFrame !== undefined) window.cancelAnimationFrame(arenaFitFrame)
  arenaFitFrame = window.requestAnimationFrame(() => {
    arenaFitFrame = undefined
    void fitArenaToViewport()
  })
}

async function fitArenaToViewport(): Promise<void> {
  await nextTick()
  const arena = arenaElement.value
  const boardColumn = boardColumnElement.value
  if (!arena || !boardColumn) return

  const viewer = boardColumn.querySelector<HTMLElement>('.viewer-shell')
  const board = viewer?.querySelector<HTMLElement>('.board-mount')
  if (!viewer || !board) return

  const viewportHeight = window.visualViewport?.height ?? window.innerHeight
  const arenaDocumentTop = arena.getBoundingClientRect().top + window.scrollY
  const availableHeight = Math.floor(viewportHeight - arenaDocumentTop - 8)
  if (availableHeight <= 0) return

  const viewerChrome = Math.max(0, viewer.getBoundingClientRect().height - board.getBoundingClientRect().height)
  const rootFontSize = Number.parseFloat(getComputedStyle(document.documentElement).fontSize) || 16
  const arenaStyle = getComputedStyle(arena)
  const boardAspect = Number.parseFloat(arenaStyle.getPropertyValue('--arena-board-aspect')) || 1
  const stackedTak = isTak.value && boardAspect < 1
  const maximumBoardSize = 42 * rootFontSize * (isTak.value ? Math.max(1, boardAspect) : 1)
  const arenaWidth = arena.clientWidth
  const gap = Number.parseFloat(arenaStyle.columnGap) || 12
  const barWidth = kibitzerEnabled.value && supportsKibitzer.value ? 1.1 * rootFontSize : 0
  let widthLimit = window.innerWidth > 1152
    ? arenaWidth - 22 * rootFontSize - barWidth - gap - (window.innerWidth > 1680 ? 28 * rootFontSize + gap : 0)
    : arenaWidth - barWidth
  if (isTak.value) {
    if (stackedTak) {
      widthLimit = arenaWidth
    } else if (window.matchMedia('(max-width: 96rem)').matches) {
      widthLimit = arenaWidth - 25 * rootFontSize - gap
    } else {
      const activityRem = Number.parseFloat(arenaStyle.getPropertyValue('--arena-activity-rem'))
      widthLimit = arenaWidth - (22 + activityRem) * rootFontSize - 2 * gap
    }
  }
  const fittedBoardSize = (chromeHeight: number) => Math.max(
    0,
    Math.min(maximumBoardSize, Math.max(180, widthLimit), stackedTak ? arenaWidth : Math.floor((availableHeight - chromeHeight) * boardAspect)),
  )

  const viewportPosition = currentViewportPosition()

  arena.style.setProperty('--arena-content-height', `${availableHeight}px`)
  arena.style.setProperty('--arena-board-size', `${fittedBoardSize(viewerChrome)}px`)

  const settledChrome = Math.max(0, viewer.getBoundingClientRect().height - board.getBoundingClientRect().height)
  arena.style.setProperty('--arena-board-size', `${fittedBoardSize(settledChrome)}px`)
  restoreViewportPosition(viewportPosition)
}

function currentViewportPosition(): ViewportPosition {
  return { left: window.scrollX, top: window.scrollY }
}

function restoreViewportPosition(position: ViewportPosition): void {
  if (window.scrollX === position.left && window.scrollY === position.top) return
  window.scrollTo(position.left, position.top)
}

async function loadDetail(background: boolean, preferredGameId?: Identifier): Promise<void> {
  controller?.abort()
  const request = new AbortController()
  controller = request
  if (!background || !data.value) loading.value = true
  if (!background) loadError.value = ''

  const pinnedGameId = routeGameId.value
  try {
    const response = await api.get<TournamentDetailResponse>(`/api/tournaments/${encodeURIComponent(tournamentId.value)}`, {
      query: {
        game_id: pinnedGameId || preferredGameId,
        page: gamePage.value,
        result: gameResult.value,
        cross_table: viewerMode.value === 'cross' || undefined,
        include_rating_summaries: false,
        schedule_page: requestedSchedulePage.value,
      },
      signal: request.signal,
    })
    if (request.signal.aborted) return
    if (!pinnedGameId && preferredGameId && response.viewer_locked) return loadDetail(background)
    applyDetail(response)
    void loadRatingSummaries(response.tournament)
    loadError.value = ''
    if (!pendingGameNavigationId) connectStream()
  } catch (error) {
    if (request.signal.aborted) return
    if (error instanceof ApiError && error.status === 404 && error.message === 'Event tournament.') {
      await router.replace({ name: 'home' })
      return
    }
    if ((error as { name?: string })?.name !== 'AbortError') {
      loadError.value = errorMessage(error, 'This tournament could not be loaded.')
    }
    return
  } finally {
    if (controller === request) {
      controller = null
      loading.value = false
    }
  }
  reconcileFollowedGame()
}

function applyDetail(response: TournamentDetailResponse): void {
  const previousGame = data.value?.viewer_game?.id
  const previousLength = data.value?.viewer_moves.length || 0
  const followedLatest = selectedPly.value >= previousLength
  const existingMessages = data.value?.chat_messages || []
  response.chat_messages = mergeMessages(response.chat_messages || [], existingMessages)
  if (data.value?.rating_summaries && sameId(data.value.tournament.id, response.tournament.id)) {
    response.rating_summaries = data.value.rating_summaries
  }
  data.value = response
  indexCrossTableGames(response.cross_table_games || [])

  if (String(previousGame ?? '') !== String(response.viewer_game?.id ?? '') || followedLatest) {
    selectedPly.value = Math.min(linkedPly.value ?? response.viewer_moves.length, response.viewer_moves.length)
  } else {
    selectedPly.value = Math.min(selectedPly.value, response.viewer_moves.length)
  }

  clockLabels.value = {
    white: response.clocks?.white || '--:--',
    black: response.clocks?.black || '--:--',
  }
  if (response.clock_state) applyClockState(response.clock_state, response.clock_state.observed_at || undefined)
  else {
    clockRuntime.value = null
    stopClock()
  }

  updateManualFollowPause(response.viewer_game)
}

async function loadRatingSummaries(tournament: TournamentDetailResponse['tournament']): Promise<void> {
  const id = String(tournament.id)
  if (ratingTournamentId !== id) {
    ratingController?.abort()
    ratingController = null
    ratingTournamentId = id
    ratingRequestedAt = 0
  }
  if (!tournament.config?.rated || !['finished', 'aborted'].includes(tournament.status)
    || ratingController || Date.now() - ratingRequestedAt < 30_000) return
  const request = new AbortController()
  ratingController = request
  ratingRequestedAt = Date.now()
  try {
    const summaries = await api.get<TournamentRatingSummary[]>(`/api/tournaments/${encodeURIComponent(id)}/rating-summaries`, {
      signal: request.signal,
    })
    if (!request.signal.aborted && data.value && tournamentId.value === id && sameId(data.value.tournament.id, id)) {
      data.value.rating_summaries = summaries
    }
  } catch {
    if (ratingController === request) ratingRequestedAt = 0
  } finally {
    if (ratingController === request) ratingController = null
  }
}

const { viewerStreamUrl, syncViewerIdentity } = useViewerPresence()

function connectStream(): void {
  if (typeof EventSource === 'undefined' || !data.value) return
  const nextKey = viewerMode.value === 'cross'
    ? `${tournamentId.value}:cross`
    : `${tournamentId.value}:${selectedGameId.value}`
  if (eventSource && streamKey === nextKey) return

  closeStream()
  streamKey = nextKey
  streamNeedsRefresh = false
  streamState.value = 'connecting'
  const query = viewerMode.value === 'cross'
    ? '?cross_table=1'
    : selectedGameId.value ? `?game_id=${encodeURIComponent(selectedGameId.value)}` : ''
  eventSource = new EventSource(viewerStreamUrl(`/tournaments/${encodeURIComponent(tournamentId.value)}/events${query}`))
  eventSource.onopen = () => {
    void syncViewerIdentity()
    streamState.value = 'live'
    if (viewerMode.value === 'cross' && streamNeedsRefresh) scheduleSnapshotRefresh()
    streamNeedsRefresh = false
  }
  eventSource.onerror = () => {
    streamState.value = 'reconnecting'
    streamNeedsRefresh = true
  }
  eventSource.addEventListener('tournament.snapshot', handleSnapshot)
  eventSource.addEventListener('game.move', handleGameMove)
  eventSource.addEventListener('engine.info', handleEngineInfo)
  eventSource.addEventListener('clock.sync', handleClockSync)
  eventSource.addEventListener('chat.message', handleChatMessage)
  eventSource.addEventListener('chat.deleted', handleChatDeleted)
  eventSource.addEventListener('chat.settings', handleChatSettings)
  eventSource.addEventListener('spectators.changed', handleSpectatorsChanged)
  eventSource.addEventListener('tournament.changed', scheduleSnapshotRefresh)
}

function closeStream(): void {
  eventSource?.close()
  eventSource = null
  streamKey = ''
  streamState.value = 'closed'
}

function handleSnapshot(event: Event): void {
  const envelope = parseEnvelope<LiveSnapshot>(event)
  if (!envelope) return
  applySnapshot(envelope.data)
}

function handleGameMove(event: Event): void {
  const envelope = parseEnvelope<GameMoveEvent>(event)
  const payload = envelope?.data
  if (payload && viewerMode.value === 'cross') {
    applyCrossTableMove(payload)
    return
  }
  if (!payload || !sameId(payload.game_id, selectedGameId.value)) return
  if (clockRuntime.value) clockRuntime.value = { ...clockRuntime.value, running: false }
  stopClock()
  if (!data.value || !payload.move || payload.move.ply !== payload.ply) {
    scheduleSnapshotRefresh()
    return
  }

  const records = data.value.viewer_moves
  const existingIndex = records.findIndex((move) => move.ply === payload.move!.ply)
  const followedLatest = selectedPly.value >= records.length
  if (existingIndex >= 0) {
    const updated = [...records]
    updated[existingIndex] = payload.move
    data.value.viewer_moves = updated
  } else {
    const latestPly = records.at(-1)?.ply
    if (latestPly !== undefined && payload.move.ply !== latestPly + 1) {
      scheduleSnapshotRefresh()
      return
    }
    data.value.viewer_moves = [...records, payload.move]
    if (followedLatest) selectedPly.value = data.value.viewer_moves.length
  }

  if (payload.clocks_ms) {
    const nextLabels = { ...clockLabels.value }
    for (const side of ['white', 'black'] as const) {
      const value = payload.clocks_ms[side]
      if (value !== null && value !== undefined) nextLabels[side] = clockLabel(value)
    }
    clockLabels.value = nextLabels
    data.value.clocks = nextLabels
    clockRuntime.value = {
      activeSide: null,
      running: false,
      clocksMs: payload.clocks_ms,
      startedAt: Date.now(),
    }
  }
}

function applyCrossTableMove(payload: GameMoveEvent): void {
  if (!data.value || payload.game_id === undefined) return
  const games = data.value.cross_table_games || []
  const index = crossTableGameIndex.get(String(payload.game_id))
  if (index === undefined) return
  if (!payload.move || payload.move.ply !== payload.ply) {
    scheduleSnapshotRefresh()
    return
  }
  const game = games[index]!
  if (payload.ply === undefined || payload.ply <= game.ply) return
  if (payload.ply !== game.ply + 1) {
    scheduleSnapshotRefresh()
    return
  }
  const fen = isTak.value
    ? takPositionText(applyTakMove(parseTakPosition(game.fen), payload.move.uci))
    : positionFen(applyUci(parseFen(game.fen), payload.move.uci, data.value.tournament.config?.variant))
  const activeSide = positionSide(fen)
  const moverSide = payload.ply % 2 === 1 ? 'white' : 'black'
  Object.assign(game, {
    fen,
    last_move: payload.move.uci,
    ply: payload.ply,
    evaluations: {
      ...game.evaluations,
      [moverSide]: {
        eval_cp: payload.move.eval_cp ?? null,
        eval_mate: payload.move.eval_mate ?? null,
        score_bound: payload.move.score_bound ?? null,
      },
    },
    active_side: activeSide,
    running: false,
    clocks_ms: payload.clocks_ms ? { ...game.clocks_ms, ...payload.clocks_ms } : game.clocks_ms,
  })
}

function handleEngineInfo(event: Event): void {
  const envelope = parseEnvelope<EngineInfoEvent>(event)
  const payload = envelope?.data
  if (!payload || !sameId(payload.game_id, selectedGameId.value)) return
  if (payload.side !== 'white' && payload.side !== 'black') return
  if (!data.value) return
  const analysis = payload.engine_data || payload as EngineAnalysis
  data.value.engine_data = {
    ...data.value.engine_data,
    [payload.side]: { ...data.value.engine_data?.[payload.side], ...analysis },
  }
}

function handleClockSync(event: Event): void {
  const envelope = parseEnvelope<ClockState>(event)
  if (envelope && viewerMode.value === 'cross') {
    applyCrossTableClock(envelope.data)
    return
  }
  if (!envelope || !sameId(envelope.data.game_id, selectedGameId.value)) return
  applyClockState(envelope.data, envelope.sent_at)
}

function applyCrossTableClock(state: ClockState): void {
  if (!data.value || state.game_id === undefined) return
  const games = data.value.cross_table_games || []
  const index = crossTableGameIndex.get(String(state.game_id))
  if (index === undefined) return
  const game = games[index]!
  Object.assign(game, {
    clocks_ms: state.clocks_ms ? { ...game.clocks_ms, ...state.clocks_ms } : game.clocks_ms,
    active_side: state.active_side !== undefined ? state.active_side : game.active_side ?? null,
    running: state.running !== undefined ? state.running : Boolean(game.running),
  })
}

function handleChatMessage(event: Event): void {
  const envelope = parseEnvelope<ChatEvent>(event)
  if (!envelope?.data.message || !sameId(envelope.data.tournament_id, tournamentId.value)) return
  appendChatMessage(envelope.data.message)
}

function handleChatDeleted(event: Event): void {
  const envelope = parseEnvelope<ChatDeletedEvent>(event)
  const payload = envelope?.data
  if (!data.value || !payload || !sameId(payload.tournament_id, tournamentId.value)) return
  if (payload.message_id === undefined) return
  data.value.chat_messages = (data.value.chat_messages || []).filter(
    (message) => !sameId(message.id, payload.message_id),
  )
}

function handleChatSettings(event: Event): void {
  const envelope = parseEnvelope<ChatSettingsEvent>(event)
  const payload = envelope?.data
  if (!data.value || !payload?.settings || !sameId(payload.tournament_id, tournamentId.value)) return
  data.value.chat_settings = { ...data.value.chat_settings, ...payload.settings }
}

function handleSpectatorsChanged(event: Event): void {
  const envelope = parseEnvelope<SpectatorEvent>(event)
  const payload = envelope?.data
  if (!data.value || !payload || !sameId(payload.tournament_id, tournamentId.value)) return
  if (payload.spectator_count === undefined) return
  data.value.spectator_count = payload.spectator_count
}

function applySnapshot(snapshot: LiveSnapshot): void {
  if (!data.value) return
  if (snapshot.spectator_count !== undefined) data.value.spectator_count = snapshot.spectator_count
  const status = snapshot.tournament?.status
  const statusChanged = status !== undefined && status !== data.value.tournament.status
  const completed = statusChanged && (status === 'finished' || status === 'aborted')
  if (completed || requestedSchedulePage.value && (
    statusChanged || snapshot.active_games && !sameGameSet(snapshot.active_games, data.value.active_games, true)
    || snapshot.standings?.some((row, index) => row.played !== data.value?.standings?.[index]?.played
      || row.los_against_next !== data.value?.standings?.[index]?.los_against_next
      || !sameId(row.engine_id, data.value?.standings?.[index]?.engine_id))
  )) scheduleSnapshotRefresh()
  loadError.value = ''
  if (viewerMode.value === 'cross') {
    if (snapshot.tournament) data.value.tournament = { ...data.value.tournament, ...snapshot.tournament }
    if (snapshot.active_games) {
      data.value.active_games = snapshot.active_games
      data.value.games = updateGames(data.value.games, snapshot.active_games)
    }
    if (snapshot.cross_table_games) {
      data.value.cross_table_games = snapshot.cross_table_games
      indexCrossTableGames(snapshot.cross_table_games)
    } else if (snapshot.active_games) {
      const activeGames = new Map(snapshot.active_games.map((game) => [String(game.id), game]))
      const boards = data.value.cross_table_games || []
      const retained = boards.filter((board) => activeGames.has(String(board.id)))
      for (const board of retained) {
        board.status = activeGames.get(String(board.id))!.status
      }
      if (retained.length !== boards.length) {
        data.value.cross_table_games = retained
        indexCrossTableGames(retained)
      }
      if (retained.length !== activeGames.size) scheduleSnapshotRefresh()
    }
    if (snapshot.standings) data.value.standings = snapshot.standings
    return
  }
  const displayedGame = data.value.viewer_game
  const activeGamesAvailable = !routeGameId.value && !isActiveGame(displayedGame)
    && !data.value.active_games.length && Boolean(snapshot.active_games?.length)
  const selectedGameLeftActiveSet = Boolean(
    displayedGame
    && isActiveGame(displayedGame)
    && sameId(displayedGame.id, selectedGameId.value)
    && snapshot.active_games
    && !snapshot.active_games.some((game) => sameId(game.id, displayedGame.id)),
  )
  if (snapshot.tournament) data.value.tournament = { ...data.value.tournament, ...snapshot.tournament }
  if (snapshot.active_games) {
    data.value.active_games = snapshot.active_games
    data.value.games = updateGames(data.value.games, snapshot.active_games)
  }

  const displayedGameUpdate = displayedGame
    ? snapshot.active_games?.find((game) => sameId(game.id, displayedGame.id))
      || data.value.games.find((game) => sameId(game.id, displayedGame.id))
    : undefined
  if (snapshot.game && sameId(snapshot.game.id, selectedGameId.value)) {
    data.value.viewer_game = { ...(data.value.viewer_game || {}), ...snapshot.game } as GameRecord
    if (snapshot.moves) {
      const followedLatest = selectedPly.value >= data.value.viewer_moves.length
      data.value.viewer_moves = snapshot.moves
      if (followedLatest) selectedPly.value = snapshot.moves.length
    }
    if (snapshot.opening) data.value.opening = snapshot.opening
    if (snapshot.engine_data) data.value.engine_data = snapshot.engine_data
    if (snapshot.clocks) {
      data.value.clocks = snapshot.clocks
      clockLabels.value = {
        white: snapshot.clocks.white || '--:--',
        black: snapshot.clocks.black || '--:--',
      }
    }
    if (snapshot.clock_state) applyClockState(snapshot.clock_state, snapshot.clock_state.observed_at || undefined)
  } else if (displayedGameUpdate && sameId(displayedGameUpdate.id, selectedGameId.value)) {
    data.value.viewer_game = { ...displayedGame, ...displayedGameUpdate } as GameRecord
  }
  if (snapshot.standings) data.value.standings = snapshot.standings

  if (selectedGameLeftActiveSet) releaseManualFollowPause(displayedGame?.id)
  if (selectedGameLeftActiveSet || activeGamesAvailable) scheduleSnapshotRefresh()
  reconcileFollowedGame()
}

function isActiveGame(game: GameRecord | null | undefined): game is GameRecord {
  return game?.status === 'assigned' || game?.status === 'live'
}

function gameIncludesEngine(game: GameRecord, engineId: Identifier): boolean {
  return (
    sameId(game.white_engine_id, engineId)
    || sameId(game.black_engine_id, engineId)
  )
}

function reconcileFollowedGame(): void {
  if (viewerMode.value === 'cross' || !data.value || !followedEngineId.value || followManuallyPaused.value || controller || pendingGameNavigationId) return
  const activeGames = data.value.active_games
    .filter((game): game is GameRecord => isActiveGame(game))
    .filter((game, index, games) => games.findIndex((candidate) => sameId(candidate.id, game.id)) === index)
  const currentGame = activeGames.find((game) => sameId(game.id, selectedGameId.value))
  const followedGames = activeGames.filter((game) => gameIncludesEngine(game, followedEngineId.value))
  const liveFollowedGame = preferredActiveGame(followedGames.filter((game) => game.status === 'live'))

  let targetGame: GameRecord | undefined
  if (currentGame && gameIncludesEngine(currentGame, followedEngineId.value)) {
    targetGame = currentGame.status === 'live' ? currentGame : liveFollowedGame || currentGame
  } else {
    targetGame = liveFollowedGame || preferredActiveGame(followedGames) || currentGame || preferredActiveGame(activeGames)
  }

  if (targetGame && !sameId(targetGame.id, selectedGameId.value)) {
    if (routeGameId.value) void navigateToGame(targetGame.id, true, 'follow')
    else void loadDetail(true, targetGame.id)
  }
}

function preferredActiveGame(games: GameRecord[]): GameRecord | undefined {
  return games.reduce<GameRecord | undefined>((preferred, game) => (
    !preferred || compareActiveGames(game, preferred) > 0 ? game : preferred
  ), undefined)
}

function compareActiveGames(left: GameRecord, right: GameRecord): number {
  const statusDifference = Number(left.status === 'live') - Number(right.status === 'live')
  if (statusDifference) return statusDifference
  const leftStartedAt = Date.parse(left.started_at || '')
  const rightStartedAt = Date.parse(right.started_at || '')
  const timeDifference = (Number.isFinite(leftStartedAt) ? leftStartedAt : 0)
    - (Number.isFinite(rightStartedAt) ? rightStartedAt : 0)
  if (timeDifference) return timeDifference
  return String(left.id).localeCompare(String(right.id), undefined, { numeric: true })
}

async function navigateToGame(
  gameId: Identifier,
  replace: boolean,
  source: GameNavigationSource,
): Promise<void> {
  const targetId = String(gameId)
  if (targetId === routeGameId.value) return
  if (source === 'manual') {
    followManuallyPaused.value = Boolean(followedEngineId.value)
    manualFollowPauseGameId.value = followedEngineId.value && data.value?.active_games.some(
      (game) => isActiveGame(game) && sameId(game.id, targetId),
    ) ? targetId : ''
    if (manualFollowPauseGameId.value) rememberManualFollowPauseGame(targetId)
    else forgetManualFollowPauseGame()
    forgetAutomaticallyFollowedGame()
  } else {
    manualFollowPauseGameId.value = ''
    forgetManualFollowPauseGame()
    rememberAutomaticallyFollowedGame(targetId)
  }
  automaticGameNavigationId = source === 'follow' ? targetId : ''
  pendingGameNavigationId = targetId
  try {
    const { tab: _tab, game_id: _game, ...query } = route.query
    const location = { path: tournamentPath(tournamentId.value, { gameId: targetId }), query }
    if (replace) await router.replace(location)
    else await router.push(location)
  } finally {
    if (pendingGameNavigationId === targetId && routeGameId.value !== targetId) pendingGameNavigationId = ''
    if (automaticGameNavigationId === targetId && routeGameId.value !== targetId) automaticGameNavigationId = ''
  }
}

function resumeFollowing(): void {
  manualFollowPauseGameId.value = ''
  forgetManualFollowPauseGame()
  followManuallyPaused.value = false
  if (selectedGameId.value) rememberAutomaticallyFollowedGame(selectedGameId.value)
  reconcileFollowedGame()
}

function updateManualFollowPause(game: GameRecord | null): void {
  if (!followManuallyPaused.value) {
    manualFollowPauseGameId.value = ''
    forgetManualFollowPauseGame()
    return
  }
  if (!game || !sameId(game.id, selectedGameId.value)) return
  if (game.status === 'assigned' || game.status === 'live') {
    if (!manualFollowPauseGameId.value) {
      manualFollowPauseGameId.value = String(game.id)
      rememberManualFollowPauseGame(game.id)
    }
    return
  }
  releaseManualFollowPause(game.id)
}

function releaseManualFollowPause(gameId: Identifier | null | undefined): void {
  if (gameId === null || gameId === undefined || !sameId(manualFollowPauseGameId.value, gameId)) return
  manualFollowPauseGameId.value = ''
  forgetManualFollowPauseGame()
  followManuallyPaused.value = false
  rememberAutomaticallyFollowedGame(gameId)
}

function scheduleSnapshotRefresh(): void {
  window.clearTimeout(refreshTimer)
  refreshTimer = window.setTimeout(() => {
    if (controller) {
      scheduleSnapshotRefresh()
      return
    }
    const game = viewerGame.value
    const preferredGameId = isActiveGame(game) && sameId(game.tournament_id, tournamentId.value) ? game.id : undefined
    void loadDetail(true, preferredGameId)
  }, 120)
}

function applyClockState(state: ClockState, observedAt?: string): void {
  if (state.game_id !== undefined && !sameId(state.game_id, selectedGameId.value)) return
  const parsedTime = Date.parse(observedAt || state.sent_at || '')
  clockRuntime.value = {
    activeSide: state.active_side || null,
    running: Boolean(state.running),
    clocksMs: state.clocks_ms || {},
    startedAt: Number.isFinite(parsedTime) ? parsedTime : Date.now(),
  }
  stopClock()
  renderClocks()
}

function renderClocks(): void {
  const runtime = clockRuntime.value
  if (!runtime) return
  const elapsed = runtime.running ? Math.max(0, Date.now() - runtime.startedAt) : 0
  const next = { ...clockLabels.value }
  for (const side of ['white', 'black'] as const) {
    let value = runtime.clocksMs[side]
    if (runtime.running && runtime.activeSide === side && value !== null && value !== undefined) {
      value = Math.max(0, value - elapsed)
    }
    if (value !== null && value !== undefined) next[side] = clockLabel(value)
  }
  clockLabels.value = next
  if (runtime.running) clockFrame = window.requestAnimationFrame(renderClocks)
}

function stopClock(): void {
  if (clockFrame !== undefined) window.cancelAnimationFrame(clockFrame)
  clockFrame = undefined
}

function analysisForSide(side: 'white' | 'black'): EngineAnalysis {
  if (isLatestPly.value) return data.value?.engine_data?.[side] || {}
  const moveIndex = latestMoveIndexForSide(side, selectedPly.value)
  const move = moveIndex >= 0 ? moves.value[moveIndex] : undefined
  if (!move) return {}
  const precedingMoves = moves.value.slice(0, moveIndex).map((item) => item.uci)
  const analysis: EngineAnalysis = {
    nps: moveNps(move),
    eval: moveEvaluation(move),
    root_fen: isTak.value
      ? takPositionText(buildTakPositions(opening.value.fen, precedingMoves).at(-1)!)
      : positionFen(buildPositions(opening.value.fen, precedingMoves, data.value?.tournament.config?.variant).at(-1)!),
  }
  if (move.depth !== undefined) analysis.depth = move.depth
  if (move.seldepth !== undefined) analysis.seldepth = move.seldepth
  if (move.nodes !== undefined) analysis.nodes = move.nodes
  if (move.hashfull !== undefined) analysis.hashfull = move.hashfull
  if (move.pv_san !== undefined) analysis.pv_san = move.pv_san
  if (move.pv !== undefined) analysis.pv = move.pv
  const info = move.info_line || move.pv
  if (info !== undefined) analysis.info = info
  return analysis
}

function clockForSide(side: 'white' | 'black'): string {
  if (isLatestPly.value) return clockLabels.value[side]
  return clockLabel(latestMoveForSide(side, selectedPly.value)?.clock_after_ms)
}

function latestMoveForSide(side: 'white' | 'black', ply: number): MoveRecord | undefined {
  const index = latestMoveIndexForSide(side, ply)
  return index >= 0 ? moves.value[index] : undefined
}

function latestMoveIndexForSide(side: 'white' | 'black', ply: number): number {
  for (let index = Math.min(ply, moves.value.length) - 1; index >= 0; index -= 1) {
    if (moveSide(index) === side) return index
  }
  return -1
}

function moveSide(index: number): 'white' | 'black' {
  const first = positionSide(opening.value.fen)
  return index % 2 === 0 ? first : first === 'white' ? 'black' : 'white'
}

function positionSide(fen: string): 'white' | 'black' {
  return (isTak.value ? parseTakPosition(fen).turn : parseFen(fen).turn) === 'w' ? 'white' : 'black'
}

function pvMoves(value: string | null | undefined): string[] {
  if (!value) return []
  const parts = value.trim().split(/\s+/)
  const pvIndex = parts.indexOf('pv')
  if (parts[0] === 'info' && pvIndex < 0) return []
  return parts
    .slice(pvIndex >= 0 ? pvIndex + 1 : 0)
    .map(normalizedUci)
    .filter((move) => /^[a-h][1-8][a-h][1-8][qrbn]?(?:,[a-h][1-8][a-h][1-8])?$/.test(move))
}

function movePv(move: MoveRecord): string[] {
  const infoPv = pvMoves(move.info_line)
  return infoPv.length ? infoPv : pvMoves(move.pv)
}

function normalizedUci(value: string): string {
  return value.trim().toLowerCase()
}

function samePosition(left: string | null | undefined, right: string): boolean {
  if (!left) return false
  return left.trim().split(/\s+/).slice(0, 3).join(' ') === right.trim().split(/\s+/).slice(0, 3).join(' ')
}

function selectGame(event: Event): void {
  const value = (event.target as HTMLSelectElement).value
  if (!value || value === selectedGameId.value) return
  void navigateToGame(value, false, 'manual')
}

function openChatGame(gameId: Identifier): void {
  void navigateToGame(gameId, false, 'manual')
}

function gameLabel(game: GameRecord): string {
  const white = engineName(data.value?.engines, game.white_engine_id, game.white_name)
  const black = engineName(data.value?.engines, game.black_engine_id, game.black_name)
  const outcome = game.result ? `, ${game.result}` : `, ${statusLabel(game.status)}`
  const leg = game.game_number ? ((game.game_number - 1) % 2) + 1 : null
  const position = game.round && game.pair_index
    ? `Round ${game.round}, board ${game.pair_index}${leg ? `, game ${leg}` : ''}`
    : 'Tournament game'
  return `${white} vs ${black}, ${position}${outcome}`
}

function tabTarget(tab: TournamentTab) {
  const { page: _, tab: _tab, game_id: _game, schedule_page: _schedule, ...query } = route.query
  return { path: tournamentPath(tournamentId.value, { tab }), query }
}

function setSchedulePage(page: number): void {
  if (page < 1 || page === schedulePage.value) return
  void router.replace({ query: { ...route.query, schedule_page: page > 1 ? String(page) : undefined } })
}

function provisionalDelta(change: number): string {
  return `(${change > 0 ? '+' : ''}${change.toLocaleString()})`
}

function viewerEloLabel(side: 'white' | 'black'): string {
  const elo = viewerElos.value[side]
  return elo ? `Final Elo ${Math.round(elo.value).toLocaleString()}` : ''
}

function viewTarget(mode: ViewerMode): RouteLocationRaw {
  const query = { ...route.query }
  if (mode === 'cross') query.view = 'cross'
  else delete query.view
  return { query }
}

function setGamePage(page: number): void {
  if (page < 1 || page > gamePages.value || page === gamePage.value) return
  const target = tabTarget('games')
  const { tab: _, game_id: _game, ...query } = route.query
  void router.push({ ...target, query: { ...query, page: page > 1 ? String(page) : undefined } })
}

function appendChatMessage(message: ChatMessage): void {
  if (!data.value) return
  data.value.chat_messages = mergeMessages(data.value.chat_messages || [], [message])
}

function mergeMessages(first: ChatMessage[], second: ChatMessage[]): ChatMessage[] {
  const result: ChatMessage[] = []
  const seen = new Set<string>()
  for (const message of [...first, ...second]) {
    const key = message.id !== undefined
      ? `id:${message.id}`
      : `${message.at || ''}:${message.display_name}:${message.text}`
    if (seen.has(key)) continue
    seen.add(key)
    result.push(message)
  }
  return normalizeMessages(result)
}

function normalizeMessages(messages: ChatMessage[]): ChatMessage[] {
  return [...messages].sort((left, right) => {
    const leftId = Number(left.id)
    const rightId = Number(right.id)
    if (Number.isFinite(leftId) && Number.isFinite(rightId)) return leftId - rightId
    if (left.at && right.at) return Date.parse(left.at) - Date.parse(right.at)
    return 0
  })
}

function updateGames(existing: GameRecord[], incoming: GameRecord[]): GameRecord[] {
  const byId = new Map(incoming.map((game) => [String(game.id), game]))
  return existing.map((game) => ({ ...game, ...byId.get(String(game.id)) } as GameRecord))
}

function sameGameSet(left: GameRecord[], right: GameRecord[], compareStatus = false): boolean {
  if (left.length !== right.length) return false
  const games = new Map(right.map((game) => [String(game.id), game.status]))
  return left.every((game) => compareStatus ? games.get(String(game.id)) === game.status : games.has(String(game.id)))
}

function indexCrossTableGames(games: CrossTableGame[]): void {
  crossTableGameIndex = new Map(games.map((game, index) => [String(game.id), index]))
}

function parseEnvelope<T>(event: Event): StreamEnvelope<T> | null {
  try {
    return JSON.parse((event as MessageEvent<string>).data) as StreamEnvelope<T>
  } catch {
    return null
  }
}

function sameId(left: Identifier | null | undefined, right: Identifier | null | undefined): boolean {
  return left !== undefined && left !== null && right !== undefined && right !== null && String(left) === String(right)
}

function queryValue(value: unknown): string {
  return Array.isArray(value) ? String(value[0] || '') : typeof value === 'string' ? value : ''
}

function readFollowedEngineId(): string {
  try {
    return localStorage.getItem(FOLLOWED_ENGINE_STORAGE_KEY) || ''
  } catch {
    return ''
  }
}

function rememberFollowedEngine(engineId: string): void {
  manualFollowPauseGameId.value = ''
  forgetManualFollowPauseGame()
  followManuallyPaused.value = false
  rememberedFollowedEngineId.value = engineId
  try {
    if (engineId) localStorage.setItem(FOLLOWED_ENGINE_STORAGE_KEY, engineId)
    else localStorage.removeItem(FOLLOWED_ENGINE_STORAGE_KEY)
  } catch {
    if (!engineId) forgetAutomaticallyFollowedGame()
    else if (selectedGameId.value) rememberAutomaticallyFollowedGame(selectedGameId.value)
    return
  }
  if (!engineId) forgetAutomaticallyFollowedGame()
  else if (selectedGameId.value) rememberAutomaticallyFollowedGame(selectedGameId.value)
}

function automaticallyFollowedGameStorageKey(): string {
  return `cope.tournament.${tournamentId.value}.automaticallyFollowedGameId`
}

function readAutomaticallyFollowedGameId(id: string): string {
  try {
    return sessionStorage.getItem(`cope.tournament.${id}.automaticallyFollowedGameId`) || ''
  } catch {
    return ''
  }
}

function rememberAutomaticallyFollowedGame(gameId: Identifier): void {
  try {
    sessionStorage.setItem(automaticallyFollowedGameStorageKey(), String(gameId))
  } catch {
    return
  }
}

function forgetAutomaticallyFollowedGame(): void {
  try {
    sessionStorage.removeItem(automaticallyFollowedGameStorageKey())
  } catch {
    return
  }
}

function manualFollowPauseStorageKey(): string {
  return `cope.tournament.${tournamentId.value}.manualFollowPauseGameId`
}

function readManualFollowPauseGameId(id: string): string {
  try {
    return sessionStorage.getItem(`cope.tournament.${id}.manualFollowPauseGameId`) || ''
  } catch {
    return ''
  }
}

function rememberManualFollowPauseGame(gameId: Identifier): void {
  try {
    sessionStorage.setItem(manualFollowPauseStorageKey(), String(gameId))
  } catch {
    return
  }
}

function forgetManualFollowPauseGame(): void {
  try {
    sessionStorage.removeItem(manualFollowPauseStorageKey())
  } catch {
    return
  }
}

</script>

<template>
  <div class="page-container tournament-page">
    <ContentState v-if="loading && !data" kind="loading" title="Loading tournament" />
    <ContentState v-else-if="loadError && !data" kind="error" :message="loadError" action-label="Try again" @action="loadDetail(false)" />

    <template v-else-if="data">
      <header ref="headingElement" class="tournament-heading">
        <div class="tournament-heading__title">
          <h1 :title="`${data.tournament.name}${headerTimeControl ? ` (${headerTimeControl})` : ''}`">
            <span class="tournament-heading__name">{{ data.tournament.name }}</span>
            <span v-if="headerTimeControl" class="tournament-heading__time-control">({{ headerTimeControl }})</span>
          </h1>
          <div class="tournament-heading__meta">
            <StatusPill :status="data.tournament.status" />
            <SpectatorCount :count="data.spectator_count ?? 0" />
            <p>
              {{ data.tournament.historical ? 'Historical results' : format ? statusLabel(format) : 'Tournament' }}
              <template v-if="viewerGame?.source_tournament_id">
                / <RouterLink :to="tournamentPath(viewerGame.source_tournament_id, { gameId: viewerGame.id })">Original game #{{ viewerGame.id }}</RouterLink>
              </template>
              <template v-if="data.tournament.current_round"> / Round {{ data.tournament.current_round }}</template>
              <template v-if="viewerMode === 'focus' && viewerGame?.result"> / {{ resultLabel(viewerGame.result) }}</template>
              <template v-if="data.tournament.status === 'scheduled' && data.tournament.scheduled_start_at"> / Starts {{ formatDate(data.tournament.scheduled_start_at, true) }}</template>
              <template v-else-if="data.tournament.status === 'running' && data.estimate?.estimated_finish_at"> / Estimated finish {{ formatDate(data.estimate.estimated_finish_at, true) }}</template>
            </p>
          </div>
        </div>

        <div class="tournament-heading__controls">
          <div class="tournament-heading__actions">
            <nav class="view-toggle" aria-label="Tournament viewer mode">
              <RouterLink :to="viewTarget('focus')" :aria-current="viewerMode === 'focus' ? 'page' : undefined">Game</RouterLink>
              <RouterLink :to="viewTarget('cross')" :aria-current="viewerMode === 'cross' ? 'page' : undefined">Multi-View</RouterLink>
            </nav>
            <div v-if="gameTotal" class="pgn-downloads">
              <a class="pgn-download" :href="tournamentPgnDownloadUrl" download>Tournament {{ isTak ? 'PTN' : 'PGN' }}</a>
              <a v-if="viewerMode === 'focus' && gamePgnDownloadUrl" class="pgn-download" :href="gamePgnDownloadUrl" download>This game</a>
            </div>
          </div>
          <div
            v-if="(viewerMode === 'focus' && viewerGames.length) || participantEngines.length"
            class="tournament-heading__pickers"
          >
            <label v-if="viewerMode === 'focus' && viewerGames.length" class="game-picker">
              <span class="game-picker__heading">
                <span>Active games</span>
                <StreamIndicator v-if="!tournamentComplete" :state="streamState" />
              </span>
              <select :value="pickerGameId" @change="selectGame">
                <option v-if="!pickerGameId" value="" disabled>Select live or assigned game</option>
                <option v-for="game in viewerGames" :key="game.id" :value="String(game.id)">{{ gameLabel(game) }}</option>
              </select>
            </label>
            <FollowEnginePicker
              v-if="viewerMode === 'focus' && participantEngines.length"
              v-model="followedEngineId"
              :engines="participantEngines"
              :state="followState"
              :state-label="followStateLabel"
              @resume="resumeFollowing"
            />
            <FollowEnginePicker
              v-else-if="participantEngines.length"
              v-model="multiViewEngineId"
              :engines="participantEngines"
              mode="filter"
            />
          </div>
        </div>
      </header>

      <p v-if="loadError" class="inline-error" role="alert">{{ loadError }} <button type="button" @click="loadDetail(true)">Try again</button></p>

      <TournamentCrossTable
        v-if="viewerMode === 'cross'"
        :variant="data.tournament.config?.variant"
        :games="crossTableGames"
        :engines="data.engines"
        :engine-filter="multiViewEngine?.name || ''"
        :stream-state="streamState"
      />

      <section v-else-if="viewerGame" ref="arenaElement" :class="{ 'arena--kibitzer': kibitzerEnabled && supportsKibitzer, 'arena--tak-reserves': isTak }" class="arena" :aria-label="`${engineName(data.engines, viewerGame.white_engine_id, viewerGame.white_name)} versus ${engineName(data.engines, viewerGame.black_engine_id, viewerGame.black_name)}`">
        <div class="engine-column">
          <EnginePanel
            v-for="side in (['black', 'white']) as ('white' | 'black')[]"
            :key="side"
            :variant="data.tournament.config?.variant"
            :side="side"
            :name="engineName(data.engines, viewerGame[`${side}_engine_id`], viewerGame[`${side}_name`])"
            :engine-id="viewerGame[`${side}_engine_id`]"
            :rating-text="viewerEloLabel(side)"
            :rating-title="viewerElos[side]?.title ?? ''"
            :clock="side === 'white' ? whiteClock : blackClock"
            :analysis="side === 'white' ? whiteAnalysis : blackAnalysis"
            :position-fen="currentPositionFen"
            :active="!isPreparing && activeSide === side"
            :loading="isPreparing"
          />
          <EvaluationGraph :kibitzer="kibitzerEnabled && supportsKibitzer ? kibitzerSamples : []" class="game-evaluation" :orientation="orientation" :searches="graphSearches" :teams="graphTeams" :selected-ply="selectedPly" :start-ply="graphStartPly" :total-plies="moves.length" @seek="selectedPly = $event" />
        </div>

        <div ref="boardColumnElement" class="board-column" :class="{ 'board-column--kibitzer': kibitzerEnabled && supportsKibitzer }">
          <KibitzerBar :game-id="String(viewerGame.id)" :ply="currentPositionPly" @evaluation="recordKibitzer" v-if="kibitzerEnabled && supportsKibitzer" :fen="currentPositionFen" :orientation="orientation" :chess960="data.tournament.config?.variant === 'dfrc'" :paused="isPreparing" />
          <ChessViewer
            :variant="data.tournament.config?.variant"
            :opening="isPreparing ? preparedOpening : opening"
            :moves="isPreparing ? [] : moves"
            :finished="viewerGame.status === 'finished'"
            :model-value="isPreparing ? 0 : selectedPly"
            :arrows="isPreparing ? [] : suggestedMoves"
            :label="`${engineName(data.engines, viewerGame.white_engine_id, viewerGame.white_name)} versus ${engineName(data.engines, viewerGame.black_engine_id, viewerGame.black_name)} replay`"
            @update:model-value="selectedPly = $event"
            @position="currentPositionFen = $event.fen; currentPositionPly = $event.ply"
            @orientation="orientation = $event"
          />
        </div>

        <aside class="activity-column" aria-label="Game activity">
          <MoveList
            class="arena-moves"
            :moves="moves.map((move) => move.san || move.uci)"
            :uci-moves="moves.map((move) => move.uci)"
            :fen="opening.fen"
            :variant="data.tournament.config?.variant"
            :book-plies="bookPlyCount"
            :model-value="selectedPly"
            @update:model-value="selectedPly = $event"
          />
          <ChatPanel
            class="arena-chat"
            :messages="orderedMessages"
            :settings="data.chat_settings || {}"
            :tournament-id="data.tournament.id"
            :game-id="viewerGame.id"
            :navigate-game="openChatGame"
            @sent="appendChatMessage"
          />
        </aside>
      </section>

      <section v-else class="empty-arena">
        <ContentState kind="empty" compact title="No game selected" />
        <ChatPanel class="empty-chat" :messages="orderedMessages" :settings="data.chat_settings || {}" :tournament-id="data.tournament.id" :navigate-game="openChatGame" @sent="appendChatMessage" />
      </section>

      <section class="tournament-data">
        <nav class="data-tabs" aria-label="Tournament information">
          <RouterLink :to="tabTarget('standings')" :aria-current="activeTab === 'standings' ? 'page' : undefined">Standings <span>{{ data.standings?.length || 0 }}</span></RouterLink>
          <RouterLink :to="tabTarget('games')" :aria-current="activeTab === 'games' ? 'page' : undefined">Games <span>{{ gameTotal }}</span></RouterLink>
          <RouterLink :to="tabTarget('settings')" :aria-current="activeTab === 'settings' ? 'page' : undefined">Settings</RouterLink>
        </nav>

        <section v-if="activeTab === 'standings'" class="data-panel" aria-labelledby="standings-title">
          <header><div><h2 id="standings-title">Standings</h2></div></header>
          <div v-if="data.standings?.length" class="table-wrap">
            <table>
              <thead><tr><th>Rank</th><th>Engine</th><th>Points</th><th>Score %</th><th>Played</th><th v-if="showElo">{{ eloHeading }}</th><th scope="col"><abbr title="Likelihood of superiority against the engine in the next row">LOS</abbr></th><th v-if="format === 'swiss'">Buchholz</th><th v-if="format === 'knockout'">Stage</th><th><span class="sr-only">View engine</span></th></tr></thead>
              <tbody>
                <tr v-for="({ standing, elo, los, losTitle }, index) in standingRows" :key="standing.engine_id">
                  <td class="rank-cell">{{ index + 1 }}</td>
                  <td><RouterLink :to="enginePath(standing.engine_id)">{{ standing.name }}</RouterLink></td>
                  <td class="number-cell">{{ standing.points }}</td>
                  <td class="number-cell">{{ scorePercentLabel(standing.score_percent) }}</td>
                  <td class="number-cell">{{ standing.played }}</td>
                  <td v-if="showElo" class="number-cell provisional-rating">
                    <span v-if="elo" :title="elo.title">
                      {{ Math.round(elo.value).toLocaleString() }}
                      <small v-if="elo.change !== null" :class="{ 'rating-gain': elo.change > 0, 'rating-loss': elo.change < 0 }">{{ provisionalDelta(elo.change) }}</small>
                    </span>
                    <span v-else :title="eloUnavailable">—<span class="sr-only">{{ eloUnavailable }}</span></span>
                  </td>
                  <td class="number-cell" :title="losTitle">{{ los }}</td>
                  <td v-if="format === 'swiss'" class="number-cell">{{ standing.buchholz ?? 0 }}</td>
                  <td v-if="format === 'knockout'" class="number-cell">{{ standing.stage ?? 0 }}</td>
                  <td class="action-cell"><RouterLink :to="enginePath(standing.engine_id)" :aria-label="`View ${standing.name}`">View</RouterLink></td>
                </tr>
              </tbody>
            </table>
          </div>
          <ContentState v-else kind="empty" compact embedded title="No standings yet" />
          <TournamentScoreCrosstable v-if="data.standings?.length" :standings="data.standings" />
        </section>

        <div v-else-if="activeTab === 'games'" class="game-sections">
          <section v-if="data.schedule" class="data-panel schedule-panel" aria-labelledby="schedule-title">
            <header><div><h2 id="schedule-title">Matchup schedule</h2></div></header>
            <div v-if="data.schedule.games.length" class="table-wrap">
              <table>
                <thead><tr><th>Round</th><th>{{ isTak ? 'Player 1' : 'White' }}</th><th>{{ isTak ? 'Player 2' : 'Black' }}</th><th>Status</th></tr></thead>
                <tbody>
                  <tr v-for="game in data.schedule.games" :key="game.id">
                    <td class="number-cell">{{ game.round }}<small class="schedule-board" v-if="game.pair_index"> / {{ game.pair_index }}</small></td>
                    <td><RouterLink :to="enginePath(game.white_engine_id)">{{ engineName(data.engines, game.white_engine_id) }}</RouterLink></td>
                    <td><RouterLink :to="enginePath(game.black_engine_id)">{{ engineName(data.engines, game.black_engine_id) }}</RouterLink></td>
                    <td>
                      <RouterLink v-if="game.status === 'live'" class="schedule-live" :to="tournamentPath(tournamentId, { gameId: game.id })">Watch live</RouterLink>
                      <span v-else>{{ game.status === 'assigned' ? 'Preparing' : 'Queued' }}</span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <ContentState v-else kind="empty" compact embedded :title="schedulePage > 1 ? 'No more matchups' : 'No upcoming matchups yet'" />
            <nav v-if="schedulePage > 1 || data.schedule.has_next" class="pagination" aria-label="Schedule pages">
              <button type="button" :disabled="schedulePage <= 1" @click="setSchedulePage(schedulePage - 1)">Previous</button>
              <span>Page {{ schedulePage.toLocaleString() }}</span>
              <button type="button" :disabled="!data.schedule.has_next" @click="setSchedulePage(schedulePage + 1)">Next</button>
            </nav>
          </section>
          <section class="data-panel" aria-labelledby="games-title">
            <header><div><h2 id="games-title">Finished games</h2></div></header>
            <GameTable v-if="data.games.length" :games="data.games" :engines="data.engines" caption="Finished tournament games" />
            <ContentState v-else kind="empty" compact embedded title="No finished games yet" />
            <nav v-if="gamePages > 1" class="pagination" aria-label="Game pages">
              <button type="button" :disabled="gamePage <= 1" @click="setGamePage(gamePage - 1)">Previous</button>
              <span>Page {{ gamePage.toLocaleString() }} of {{ gamePages.toLocaleString() }}</span>
              <button type="button" :disabled="gamePage >= gamePages" @click="setGamePage(gamePage + 1)">Next</button>
            </nav>
          </section>
        </div>

        <section v-else class="data-panel settings-panel" aria-labelledby="settings-title">
          <header><div><h2 id="settings-title">Settings</h2></div></header>
          <dl v-if="settingsRows.length" class="settings-list">
            <div v-for="row in settingsRows" :key="row.label"><dt>{{ row.label }}</dt><dd>{{ row.value }}</dd></div>
          </dl>
          <ContentState v-else kind="empty" compact embedded title="No settings recorded" />

          <div v-if="data.engine_hardware?.length" class="hardware-section">
            <h3>Engine hardware</h3>
            <div class="table-wrap">
              <table>
                <thead><tr><th>Engine</th><th>Hash</th><th>Threads</th><th>Active hardware</th></tr></thead>
                <tbody>
                  <tr v-for="row in data.engine_hardware" :key="row.engine_id">
                    <td><RouterLink :to="enginePath(row.engine_id)">{{ row.name }}</RouterLink></td>
                    <td>{{ row.hash || '-' }}</td>
                    <td>{{ row.threads || '-' }}</td>
                    <td>{{ row.hardware || 'Not reported' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </section>
      </section>
    </template>
  </div>
</template>

<style scoped>
.tournament-page {
  --arena-board-size: clamp(30rem, calc(100dvh - 15rem), 42rem);
  --arena-content-height: calc(var(--arena-board-size) + 6.35rem);
  position: relative;
  display: grid;
  overflow-anchor: none;
  width: 100%;
  gap: var(--space-md, 1rem);
  padding-inline: clamp(0.75rem, 1.5vw, 1.75rem);
  padding-block: 0.55rem 3rem;
}

.tournament-heading {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  min-width: 0;
  gap: 1rem;
  padding-block-end: 0.55rem;
  border-block-end: 1px solid var(--color-border, #d5dbe1);
}

.tournament-heading__title {
  display: grid;
  align-items: center;
  min-width: 0;
  gap: 0.2rem;
}

.tournament-heading__meta {
  display: flex;
  align-items: center;
  gap: 0.55rem;
  min-width: 0;
}

.tournament-heading__meta :deep(.status-pill),
.tournament-heading__meta :deep(.spectator-count) {
  flex: 0 0 auto;
}

.tournament-heading__meta :deep(.status-pill) {
  min-height: 1.35rem;
  font-size: 0.62rem;
}

.tournament-heading h1,
.tournament-heading p,
.game-facts {
  margin: 0;
}

.tournament-heading h1 {
  display: flex;
  align-items: baseline;
  gap: 0.3em;
  min-width: 0;
  font-size: clamp(1.15rem, 1.6vw, 1.65rem);
  letter-spacing: -0.035em;
  line-height: 1.2;
  white-space: nowrap;
}

.tournament-heading__name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

.tournament-heading__time-control {
  flex: 0 0 auto;
}

.tournament-heading__meta > p {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--color-text-muted, #607080);
  font-size: 0.7rem;
}

.tournament-heading__controls {
  display: flex;
  align-items: end;
  gap: 0.6rem;
  min-width: 0;
}

.tournament-heading__actions {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  min-width: 0;
}

.tournament-heading__pickers {
  display: flex;
  align-items: end;
  gap: 0.6rem;
  min-width: 0;
}

.view-toggle {
  display: flex;
  gap: 0.12rem;
  padding: 0.16rem;
  border: 1px solid var(--color-border, #d5dbe1);
  border-radius: var(--radius-sm, 0.35rem);
  background: var(--color-surface-sunken, #edf2f7);
}

.view-toggle a {
  display: inline-flex;
  min-height: 2rem;
  align-items: center;
  padding-inline: 0.65rem;
  border-radius: calc(var(--radius-sm, 0.35rem) - 0.12rem);
  color: var(--color-text-muted, #607080);
  font-size: 0.7rem;
  font-weight: 750;
  text-decoration: none;
  white-space: nowrap;
}

.view-toggle a:hover {
  color: var(--color-text, #17202a);
}

.view-toggle a[aria-current='page'] {
  background: var(--color-surface, #fff);
  box-shadow: var(--shadow-xs, 0 1px 2px rgb(0 0 0 / 6%));
  color: var(--color-accent, #2f78c4);
}

.view-toggle a:focus-visible {
  outline: 2px solid var(--color-accent, #2f78c4);
  outline-offset: 1px;
}

.pgn-download {
  display: inline-flex;
  min-height: 2.35rem;
  align-items: center;
  padding-inline: 0.8rem;
  border: 1px solid var(--color-border, #d5dbe1);
  border-radius: var(--radius-sm, 0.35rem);
  color: var(--color-text-muted, #607080);
  font-size: 0.72rem;
  font-weight: 730;
  text-decoration: none;
  white-space: nowrap;
}

.pgn-download:hover {
  border-color: var(--color-border-strong, #99a8bb);
  color: var(--color-text, #17202a);
  background: color-mix(in srgb, var(--color-text, #17202a) 4%, transparent);
}

.game-picker,
.follow-engine-picker {
  display: grid;
  gap: 0.25rem;
  min-width: 0;
  color: var(--color-text-muted, #607080);
  font-size: 0.64rem;
  font-weight: 700;
}

.pgn-downloads {
  display: flex;
  align-items: center;
  gap: 0.35rem;
}

.game-picker {
  width: clamp(12rem, 19vw, 22rem);
}

.follow-engine-picker {
  width: clamp(11rem, 14vw, 16rem);
}

.game-picker__heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
}

.game-picker__heading > span:first-child {
  color: var(--color-text-muted, #607080);
}

.game-picker__heading :deep(.stream-indicator) {
  font-size: 0.64rem;
  font-weight: 650;
}

.game-picker__heading :deep(.stream-indicator > span) {
  width: 0.4rem;
  height: 0.4rem;
}

.tournament-heading select {
  width: 100%;
  min-width: 0;
  min-height: 2.35rem;
  padding: 0.4rem 2rem 0.4rem 0.65rem;
  border: 1px solid var(--color-border, #d5dbe1);
  border-radius: var(--radius-sm, 0.35rem);
  background: var(--color-surface, #fff);
  color: var(--color-text, #17202a);
  font: inherit;
  font-size: 0.77rem;
  text-overflow: ellipsis;
}

.tournament-heading__pickers :deep(.follow-picker__trigger) {
  min-height: 2.35rem;
  padding-block: 0.25rem;
}

.tournament-heading__pickers :deep(.follow-picker__selection) {
  line-height: 1.15;
}

.tournament-heading select:focus {
  border-color: var(--color-accent, #2f78c4);
  outline: 2px solid color-mix(in srgb, var(--color-accent, #2f78c4) 20%, transparent);
}

.inline-error {
  margin: 0;
  padding: 0.65rem 0.8rem;
  border: 1px solid color-mix(in srgb, var(--color-danger, #b42318) 25%, transparent);
  border-radius: var(--radius-sm, 0.35rem);
  background: color-mix(in srgb, var(--color-danger, #b42318) 7%, transparent);
  color: var(--color-danger, #b42318);
  font-size: 0.75rem;
}

.inline-error button {
  padding: 0;
  border: 0;
  background: none;
  color: inherit;
  font: inherit;
  font-weight: 750;
  text-decoration: underline;
  cursor: pointer;
}

.arena {
  display: grid;
  grid-template-columns: minmax(22rem, 26rem) var(--arena-board-size) minmax(calc(var(--arena-activity-rem, 28) * 1rem), 1fr);
  gap: clamp(0.7rem, 1.5vw, 1.2rem);
  align-items: start;
  height: var(--arena-content-height);
  min-height: 0;
}

.arena--tak-reserves {
  --arena-board-aspect: 1.2916667;
  --arena-activity-rem: 24;
  min-width: 0;
}

.engine-column,
.activity-column {
  display: grid;
  min-height: 0;
  gap: var(--space-sm, 0.5rem);
}

.engine-column {
  grid-template-rows: repeat(2, minmax(0, 1fr)) minmax(9rem, .7fr);
  height: var(--arena-content-height);
}

 .arena--kibitzer { grid-template-columns: minmax(22rem, 26rem) calc(var(--arena-board-size) + 1.1rem) minmax(28rem, 1fr); }
.game-evaluation { min-height: 9rem; }
.game-sections { display: grid; gap: .85rem; min-width: 0; }
.provisional-rating { white-space: nowrap; }
.provisional-rating small, .schedule-board { color: var(--color-text-muted); font-size: .7em; }
.provisional-rating .rating-gain { color: var(--color-success); }
.provisional-rating .rating-loss { color: var(--color-danger); }
.schedule-panel td { white-space: nowrap; }
.schedule-panel .schedule-live { color: var(--color-success); }
.engine-column :deep(.engine-panel) { min-height: 0; grid-template-rows: auto auto minmax(0, 1fr); gap: .4rem; padding: .65rem; }
.engine-column :deep(.evaluation strong) { font-size: 2rem; }
.engine-column :deep(.engine-panel__body) { grid-template-columns: minmax(0, 1fr) 5.5rem; gap: .6rem; overflow: hidden; }
.engine-column :deep(.engine-panel__details) { grid-template-rows: auto minmax(0, 1fr); gap: .4rem; }
.engine-column :deep(.pv-preview .chess-viewer) { width: min(100%, 5rem); }
@media (max-width: 72rem) { .engine-column :deep(.engine-panel) { min-height: 13rem; } }
.board-column {
  width: var(--arena-board-size);
  min-width: 0;
  justify-self: center;
}

.activity-column {
  grid-template-columns: repeat(2, minmax(0, 1fr));
  grid-template-rows: minmax(0, 1fr);
  height: var(--arena-content-height);
}

.activity-column > * {
  min-width: 0;
  min-height: 0;
  height: 100%;
}

.game-facts {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  grid-template-rows: repeat(2, minmax(0, 1fr));
  gap: 1px;
  height: 6.35rem;
  overflow: hidden;
  border: 1px solid var(--color-border, #d5dbe1);
  border-radius: var(--radius-md, 0.5rem);
  background: var(--color-border, #d5dbe1);
}

.game-facts div {
  min-width: 0;
  padding: 0.65rem 0.75rem;
  background: var(--color-surface, #fff);
}

.game-facts dt {
  color: var(--color-text-muted, #607080);
  font-size: 0.59rem;
  font-weight: 750;
  letter-spacing: 0.04em;
  text-transform: uppercase;
}

.game-facts dd {
  overflow: hidden;
  margin: 0.18rem 0 0;
  font-size: 0.75rem;
  font-weight: 700;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.empty-arena {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(18rem, 0.36fr);
  gap: var(--space-md, 1rem);
  height: min(36rem, calc(100dvh - 8rem));
  min-height: 0;
}

.empty-arena > * {
  min-height: 0;
}

.tournament-data {
  display: grid;
  gap: var(--space-sm, 0.5rem);
  margin-block-start: var(--space-md, 1rem);
}

.data-tabs {
  display: flex;
  gap: 0.3rem;
  overflow-x: auto;
}

.data-tabs a {
  display: inline-flex;
  min-height: 2.35rem;
  align-items: center;
  gap: 0.45rem;
  padding-inline: 0.85rem;
  border: 1px solid transparent;
  border-radius: var(--radius-sm, 0.35rem);
  color: var(--color-text-muted, #607080);
  font-size: 0.78rem;
  font-weight: 730;
  text-decoration: none;
  white-space: nowrap;
}

.data-tabs a:hover { color: var(--color-text, #17202a); background: color-mix(in srgb, var(--color-text, #17202a) 5%, transparent); }
.data-tabs a[aria-current='page'] { border-color: color-mix(in srgb, var(--color-accent, #2f78c4) 24%, transparent); background: color-mix(in srgb, var(--color-accent, #2f78c4) 9%, var(--color-surface, #fff)); color: var(--color-accent, #2f78c4); }
.data-tabs a span { color: inherit; font-size: 0.64rem; opacity: 0.75; }

.data-panel {
  overflow: hidden;
  border: 1px solid var(--color-border, #d5dbe1);
  border-radius: var(--radius-lg, 0.75rem);
  background: var(--color-surface, #fff);
}

.data-panel > header {
  padding: var(--space-md, 1rem);
  border-block-end: 1px solid var(--color-border, #d5dbe1);
}

.data-panel h2,
.data-panel header p,
.hardware-section h3 {
  margin: 0;
}

.data-panel h2 { font-size: 1rem; }
.data-panel header p { margin-block-start: 0.18rem; color: var(--color-text-muted, #607080); font-size: 0.7rem; }

.table-wrap { overflow-x: auto; }
.data-panel table { width: 100%; border-collapse: collapse; font-size: 0.82rem; }
.data-panel th,
.data-panel td { padding: 0.72rem 0.85rem; border-block-end: 1px solid var(--color-border, #d5dbe1); text-align: start; }
.data-panel th { color: var(--color-text-muted, #607080); font-size: 0.63rem; letter-spacing: 0.04em; text-transform: uppercase; white-space: nowrap; }
.data-panel tbody tr:last-child td { border-block-end: 0; }
.data-panel tbody tr:hover { background: color-mix(in srgb, var(--color-accent, #2f78c4) 4.5%, transparent); }
.data-panel td a { color: inherit; font-weight: 700; text-decoration: none; }
.data-panel td a:hover { color: var(--color-accent, #2f78c4); text-decoration: underline; text-underline-offset: 0.16em; }
.pagination { align-items: center; border-top: 1px solid var(--color-border, #d5dbe1); display: flex; gap: 0.75rem; justify-content: flex-end; padding: 0.75rem 0.85rem; }
.pagination button { border: 1px solid var(--color-border, #d5dbe1); border-radius: 0.35rem; background: var(--color-surface, #fff); color: inherit; cursor: pointer; font: inherit; padding: 0.4rem 0.65rem; }
.pagination button:disabled { cursor: default; opacity: 0.45; }
.pagination span { color: var(--color-text-muted, #607080); font-size: 0.72rem; }
.rank-cell { width: 4rem; color: var(--color-text-muted, #607080); font-variant-numeric: tabular-nums; }
.number-cell { width: 6rem; font-weight: 730; font-variant-numeric: tabular-nums; }
.action-cell { width: 4rem; text-align: end !important; }
.action-cell a { color: var(--color-accent, #2f78c4) !important; font-size: 0.72rem; }

.settings-list {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(15rem, 1fr));
  gap: 1px;
  margin: 0;
  background: var(--color-border, #d5dbe1);
}

.settings-list div {
  min-width: 0;
  padding: 0.85rem 1rem;
  background: var(--color-surface, #fff);
}

.settings-list dt { color: var(--color-text-muted, #607080); font-size: 0.62rem; font-weight: 750; letter-spacing: 0.04em; text-transform: uppercase; }
.settings-list dd { margin: 0.22rem 0 0; font-size: 0.8rem; font-weight: 650; overflow-wrap: anywhere; }

.hardware-section { border-block-start: 1px solid var(--color-border, #d5dbe1); }
.hardware-section h3 { padding: 0.85rem 1rem; border-block-end: 1px solid var(--color-border, #d5dbe1); font-size: 0.88rem; }

@media (max-width: 96rem) {
  .arena { grid-template-columns: minmax(25rem, 1fr) var(--arena-board-size); height: auto; }
  .engine-column { grid-column: 1; grid-row: 1; }
  .board-column { grid-column: 2; grid-row: 1; }
  .activity-column { grid-column: 1 / -1; grid-row: 2; grid-template-columns: repeat(2, minmax(0, 1fr)); grid-template-rows: minmax(24rem, 34rem); height: min(34rem, calc(100dvh - 8rem)); }
}

@media (max-width: 58rem) {
  .tournament-heading { grid-template-columns: minmax(0, 1fr); gap: 0.5rem; }
  .tournament-heading__controls { overflow-x: auto; padding: 0.15rem 0.15rem 0.3rem; }
  .tournament-heading__actions,
  .tournament-heading__pickers { flex: 0 0 auto; }
  .arena { grid-template-columns: 1fr; }
  .arena--tak-reserves { --arena-board-aspect: .8571429; }
  .engine-column { grid-column: 1; grid-row: 2; grid-template-columns: 1fr 1fr; grid-template-rows: auto auto; height: auto; }
  .engine-column .game-evaluation { grid-column: 1 / -1; }
  .board-column { grid-column: 1; grid-row: 1; width: min(100%, var(--arena-board-size)); }
  .activity-column { grid-column: 1; grid-row: 3; }
}

@media (max-width: 40rem) {
  .engine-column { grid-template-columns: 1fr; }
  .engine-column .game-evaluation { grid-column: 1; }
  .activity-column { grid-template-columns: 1fr; grid-template-rows: minmax(12rem, 19rem) minmax(18rem, 26rem); }
  .empty-arena { grid-template-columns: 1fr; height: auto; }
  .empty-chat { height: min(36rem, calc(100dvh - 8rem)); }
  .settings-list { grid-template-columns: 1fr; }
}
</style>

<style scoped>
.board-column--kibitzer { display: grid; grid-template-columns: 1.1rem minmax(0, 1fr); gap: 0; width: min(100%, calc(var(--arena-board-size) + 1.1rem)); align-items: start; }
.board-column--kibitzer :deep(.board-mount) { border-top-left-radius: 0; border-bottom-left-radius: 0; border-left: 0; }
@media (max-width: 105rem) {
  .arena--kibitzer { grid-template-columns: minmax(19rem, 24rem) calc(var(--arena-board-size) + 1.1rem); }
  .arena--kibitzer .activity-column { grid-column: 1 / -1; grid-row: 2; }
  .arena--kibitzer .board-column { grid-column: 2; grid-row: 1; }
}
@media (max-width: 72rem) {
  .arena--kibitzer { grid-template-columns: minmax(0, 1fr); height: auto; }
  .arena--kibitzer .board-column { grid-column: 1; grid-row: 1; }
  .arena--kibitzer .engine-column { grid-column: 1; grid-row: 2; height: auto; }
  .arena--kibitzer .activity-column { grid-column: 1; grid-row: 3; }
}
</style>
