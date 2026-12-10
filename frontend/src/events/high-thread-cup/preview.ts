import type { EventSummary } from "@/types/events";

export const cupStart = "2027-01-16T17:00:00Z";
export const cupTheme = {
  "--event-view-background": "#100e0c",
  "--event-view-text": "#f6efdf",
  "--event-view-glow": "#49311e",
  "--event-view-stage-glow": "#49311e30",
  "--event-view-schedule": "#c8b49b",
  "--event-view-status-icon": "#c59e72",
  "--event-view-status-label": "#b4a18a",
  "--event-view-status-text": "#f0d4b0",
  "--event-countdown-music-background": "#241c13",
  "--event-view-accent": "#e9b77c",
  "--event-view-highlight": "#ffe0b4",
  "--event-view-muted": "#b4a18a",
  "--event-view-border": "#e9b77c30",
};
export const cupPreview: EventSummary = {
  record: {
    id: -240, slug: "high-thread-cup-test", handler_key: "high-thread-cup-preview", handler_version: 1,
    title: "High Thread Cup Test", subtitle: "240 threads per engine", summary: "", description: "", rules: "",
    status: "scheduled", featured: false, published_at: null, scheduled_start_at: cupStart,
    scheduled_end_at: null, started_at: null, finished_at: null, theme: cupTheme, revision: 0,
    created_at: "", updated_at: "",
  },
  counts: { stages: 0, sessions: 0, cast: 0, contests: 0, updates: 0, awards: 0 },
  next_session: null,
  handler: { key: "high-thread-cup-preview", label: "Knockout cup", required_version: 1, installed_version: null, available: false, current: false },
};
