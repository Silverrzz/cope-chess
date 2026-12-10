<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";

import { api } from "@/api/client";
import ContentState from "@/components/public/ContentState.vue";
import AppIcon from "@/components/ui/AppIcon.vue";
import GenericArchiveHero from "@/events/GenericArchiveHero.vue";
import CupHero from "@/events/high-thread-cup/CupHero.vue";
import { eventComponents } from "@/events/registry";
import type { EventSummary, PublicEventListResponse } from "@/types/events";

const response = ref<PublicEventListResponse | null>(null);
const loading = ref(true);
const loadError = ref("");
const query = ref("");
const nowMs = ref(Date.now());
const clockOffsetMs = ref(0);
let timer: number | undefined;

const liveEvents = computed(() => (response.value?.events ?? []).filter((event) => ["live", "intermission"].includes(event.record.status)));
const upcomingEvents = computed(() => (response.value?.events ?? []).filter((event) => ["announced", "scheduled", "postponed"].includes(event.record.status)));
const pastEvents = computed(() => (response.value?.events ?? []).filter((event) => ["completed", "cancelled"].includes(event.record.status)));
const visibleEvents = computed(() => {
  const needle = query.value.trim().toLocaleLowerCase();
  return pastEvents.value.filter((event) => {
    if (!needle) return true;
    return [event.record.title, event.handler.label]
      .some((value) => value.toLocaleLowerCase().includes(needle));
  });
});

onMounted(() => {
  void load();
  timer = window.setInterval(() => { nowMs.value = Date.now() + clockOffsetMs.value; }, 1000);
});

onBeforeUnmount(() => {
  if (timer !== undefined) window.clearInterval(timer);
});

async function load(): Promise<void> {
  loading.value = true;
  loadError.value = "";
  try {
    response.value = await api.get<PublicEventListResponse>("/api/events");
    const serverTime = Date.parse(response.value.server_time);
    clockOffsetMs.value = Number.isFinite(serverTime) ? serverTime - Date.now() : 0;
    nowMs.value = Date.now() + clockOffsetMs.value;
  } catch (error) {
    loadError.value = error instanceof Error ? error.message : "The event archive could not be loaded.";
  } finally {
    loading.value = false;
  }
}

function eventComponent(event: EventSummary) {
  return eventComponents(event.handler)?.archive ?? GenericArchiveHero;
}
</script>

<template>
  <div class="events-page">
    <div v-if="loading" class="page-container state-wrap"><ContentState kind="loading" title="Opening the event archive" /></div>
    <div v-else-if="loadError" class="page-container state-wrap"><ContentState kind="error" :message="loadError" action-label="Try again" @action="load" /></div>
    <template v-else-if="response">
      <h1 class="sr-only">Events</h1>

      <section v-if="liveEvents.length" class="upcoming-section" aria-labelledby="live-events-title">
        <div class="section-heading section-header page-container"><h2 id="live-events-title">Live events</h2></div>
        <component v-for="event in liveEvents" :is="eventComponent(event)" :key="event.record.id" :summary="event" :current="true" :now-ms="nowMs" />
      </section>

      <section class="upcoming-section" aria-labelledby="upcoming-events-title">
        <div class="section-heading section-header page-container"><h2 id="upcoming-events-title">Upcoming events</h2></div>
        <CupHero :now-ms="nowMs" />
        <component v-for="event in upcomingEvents" :is="eventComponent(event)" :key="event.record.id" :summary="event" :current="true" :now-ms="nowMs" />
      </section>

      <section class="archive-section" aria-labelledby="event-archive-title">
        <div class="archive-header section-header page-container">
          <div class="section-heading"><h2 id="event-archive-title">Past events</h2></div>
          <div class="archive-tools">
            <label class="archive-search"><AppIcon name="search" :size="17" /><span class="sr-only">Search past events</span><input v-model="query" type="search" placeholder="Search events" /></label>
          </div>
        </div>

        <div v-if="visibleEvents.length" class="archive-list">
          <component v-for="event in visibleEvents" :is="eventComponent(event)" :key="event.record.id" :summary="event" :now-ms="nowMs" />
        </div>
        <div v-else class="archive-empty page-container"><AppIcon name="archive" :size="22" /><strong>{{ pastEvents.length ? "No events match your search" : "No past events" }}</strong></div>
      </section>
    </template>
  </div>
</template>

<style scoped>
.events-page { margin-block: calc(0px - clamp(var(--space-6), 4vw, var(--space-12))) -3rem; }
.state-wrap { padding-block: 3rem; }
.upcoming-section, .archive-section { display: grid; }
.section-heading { display: grid; gap: .25rem; }
.section-heading h2 { margin: 0; font-size: clamp(1.6rem, 3vw, 2.25rem); letter-spacing: -.035em; }
.section-header { padding-block: 1rem; }
.archive-empty { display: flex; align-items: center; gap: .8rem; min-height: 6rem; margin-bottom: 2rem; border: 1px dashed var(--color-border-strong); border-radius: var(--radius-lg); color: var(--color-text-muted); }
.archive-empty strong { color: var(--color-text); font-size: .82rem; }
.archive-header { display: grid; gap: 1.25rem; }
.archive-tools { display: flex; align-items: center; gap: 1rem; }
.archive-search { display: flex; width: min(22rem, 100%); min-height: 2.35rem; align-items: center; gap: .45rem; border: 1px solid var(--color-border-strong); border-radius: var(--radius-round); background: var(--color-surface-raised); padding: 0 .75rem; color: var(--color-text-muted); }
.archive-search:focus-within { border-color: var(--color-focus); box-shadow: 0 0 0 3px color-mix(in srgb, var(--color-focus) 18%, transparent); }
.archive-search input { width: 100%; min-width: 0; border: 0; outline: 0; background: transparent; color: var(--color-text); font: inherit; font-size: .76rem; }
.archive-list { display: grid; }
.archive-empty { margin-block: 1rem 5rem; }
@media (max-width: 44rem) { .archive-search { width: 100%; } }
</style>
