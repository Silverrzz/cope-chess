<script setup lang="ts">
import type { EventDetailResponse } from "@/types/events";
import EventAnnouncement from "../EventAnnouncement.vue";
import CupArt from "./CupArt.vue";
import CupCircuit from "./CupCircuit.vue";
import { cupPreview, cupTheme } from "./preview";

const detail: EventDetailResponse = {
  event: cupPreview.record,
  handler: cupPreview.handler,
  counts: cupPreview.counts,
  server_time: "",
  arena_available: false,
  stages: [], sessions: [], cast: [], contests: [], contest_cast: [], updates: [], awards: [],
  chat_messages: [], chat_settings: { enabled: false }, custom: null,
};
</script>

<template>
  <EventAnnouncement :detail="detail" :countdown-music="true" :style="cupTheme">
    <template #backdrop><CupCircuit /></template>
    <template #art><CupArt /></template>
    <template #kicker>Knockout cup · 240 threads per engine</template>
    <template #title>High Thread <span>Cup Test</span></template>
    <template #schedule>16 January 2027 · 17:00 UTC</template>
  </EventAnnouncement>
</template>
