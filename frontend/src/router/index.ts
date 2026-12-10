import { createRouter, createWebHistory } from "vue-router";

import AdminLayout from "@/components/layout/AdminLayout.vue";
import AuthLayout from "@/components/layout/AuthLayout.vue";
import PublicLayout from "@/components/layout/PublicLayout.vue";
import { useSessionStore } from "@/stores/session";
import { resolvePublicUrl } from "./publicUrls";

const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes: [
    {
      path: "/forms",
      component: PublicLayout,
      meta: { requiresPlatformAccess: true },
      children: [
        { path: "", name: "forms", component: () => import("@/pages/public/FormsDirectoryPage.vue"), meta: { title: "Forms" } },
        { path: "ballots/:slug", redirect: { name: "forms" } },
        { path: "tools/voter-proof/:slug", redirect: { name: "forms" } },
        { path: "responses", name: "my-submissions", component: () => import("@/pages/public/MySubmissionsPage.vue"), meta: { title: "My submissions" } },
        { path: "responses/:id", name: "form-response", component: () => import("@/pages/public/FormResponsePage.vue"), props: true, meta: { title: "Private response" } },
        { path: ":slug", name: "public-form", component: () => import("@/pages/public/PublicFormPage.vue"), props: true, meta: { title: "Form" } },
      ],
    },
    {
      path: "/",
      component: PublicLayout,
      meta: { requiresPlatformAccess: true },
      children: [
        {
          path: "",
          name: "home",
          component: () => import("@/pages/public/HomePage.vue"),
          meta: { title: "Home" },
        },
        {
          path: "events",
          name: "events",
          component: () => import("@/pages/public/EventsPage.vue"),
          meta: { title: "Events" },
        },
        {
          path: "events/high-thread-cup-test",
          name: "high-thread-cup-preview",
          component: () => import("@/events/high-thread-cup/CupPage.vue"),
          meta: { title: "High Thread Cup Test" },
        },
        {
          path: "events/:slug/arena",
          name: "event-arena",
          component: () => import("@/pages/public/EventPage.vue"),
          props: (route) => ({ slug: route.params.slug, arena: true }),
          meta: { title: "Event arena" },
        },
        {
          path: "events/:slug",
          name: "event",
          component: () => import("@/pages/public/EventPage.vue"),
          props: true,
          meta: { title: "Event" },
        },
        {
          path: "tournaments",
          name: "tournaments",
          component: () => import("@/pages/public/TournamentsPage.vue"),
          meta: { title: "Tournaments" },
        },
        {
          path: "tournaments/:id/:section(standings|games|settings)?/:gameId(\\d+)?",
          name: "tournament",
          component: () => import("@/pages/public/TournamentPage.vue"),
          props: true,
          meta: { title: "Tournament" },
        },
        {
          path: "ratings/:id?",
          name: "ratings",
          component: () => import("@/pages/public/RatingsPage.vue"),
          meta: { title: "Ratings" },
        },
        { path: "quorum/ballots/:id", name: "quorum-ballot", component: () => import("@/pages/public/QuorumBallotPage.vue"), meta: { title: "Quorum ballot", requiresPlatformAccess: false } },
        { path: "quorum/verify", name: "quorum-verify", component: () => import("@/pages/public/QuorumVerifyPage.vue"), meta: { title: "Verify Quorum evidence", requiresPlatformAccess: false } },
        { path: "quorum/tools", redirect: { name: "quorum" } },
        { path: "quorum", name: "quorum", component: () => import("@/pages/public/QuorumPage.vue"), meta: { title: "Quorum", requiresPlatformAccess: false } },
        {
          path: "donors",
          name: "donors",
          component: () => import("@/pages/public/DonorsPage.vue"),
          meta: { title: "Donors" },
        },
        {
          path: "engines",
          name: "engines",
          component: () => import("@/pages/public/EnginesPage.vue"),
          meta: { title: "Engines" },
        },
        {
          path: "engines/:id/versions/:version",
          name: "engine-version",
          component: () => import("@/pages/public/EnginePage.vue"),
          meta: { title: "Engine version" },
        },
        {
          path: "engines/:id",
          name: "engine",
          component: () => import("@/pages/public/EnginePage.vue"),
          props: true,
          meta: { title: "Engine" },
        },
        {
          path: ":pathMatch(.*)*",
          name: "not-found",
          component: () => import("@/pages/NotFoundPage.vue"),
          meta: { title: "Page not found" },
        },
      ],
    },
    {
      path: "/auth",
      component: AuthLayout,
      children: [
        {
          path: "/admin/login",
          name: "admin-login",
          component: () => import("@/pages/admin/LoginPage.vue"),
          meta: { title: "Admin sign in", guestOnly: true },
        },
      ],
    },
    {
      path: "/admin",
      component: AdminLayout,
      meta: { requiresAdmin: true },
      children: [
        { path: "activity", name: "admin-activity", component: () => import("@/pages/admin/ActivityPage.vue"), meta: { title: "Activity" } },
        { path: "quorum", name: "admin-quorum", component: () => import("@/pages/admin/QuorumPage.vue"), meta: { title: "Quorum" } },
        { path: "forms", name: "admin-form-collections", alias: "forms/collections", component: () => import("@/pages/admin/FormsPage.vue"), meta: { title: "Forms" } },
        { path: "forms/new-ballot", redirect: { name: "admin-form-collections" } },
        { path: "forms/ballots/:slug", redirect: { name: "admin-form-collections" } },
        { path: "forms/:id", name: "admin-form-editor", component: () => import("@/pages/admin/FormEditorPage.vue"), props: true, meta: { title: "Form editor" } },
        {
          path: "form-responses",
          redirect: (to) => typeof to.query.form === "string" && to.query.form
            ? { name: "admin-form-editor", params: { id: to.query.form }, query: { view: "responses" } }
            : { name: "admin-form-collections", query: {} },
        },
        { path: "form-responses/:id", name: "admin-form-response", component: () => import("@/pages/public/FormResponsePage.vue"), props: true, meta: { title: "Review response" } },
        {
          path: "",
          name: "admin-dashboard",
          component: () => import("@/pages/admin/DashboardPage.vue"),
          meta: { title: "Dashboard" },
        },
        {
          path: "events",
          name: "admin-events",
          component: () => import("@/pages/admin/AdminEventsPage.vue"),
          meta: { title: "Manage events" },
        },
        {
          path: "events/:id",
          name: "admin-event",
          component: () => import("@/pages/admin/EventControlRoomPage.vue"),
          props: true,
          meta: { title: "Event control room" },
        },
        {
          path: "tournaments",
          name: "admin-tournaments",
          component: () => import("@/pages/admin/AdminTournamentsPage.vue"),
          meta: { title: "Manage tournaments" },
        },
        {
          path: "ratings",
          name: "admin-ratings",
          component: () => import("@/pages/admin/AdminRatingsPage.vue"),
          meta: { title: "Manage ratings" },
        },
        {
          path: "ratings/:id",
          name: "admin-rating-list",
          component: () => import("@/pages/admin/AdminRatingListPage.vue"),
          props: true,
          meta: { title: "Rating list" },
        },
        {
          path: "tournaments/new",
          name: "admin-tournament-new",
          component: () => import("@/pages/admin/TournamentFormPage.vue"),
          meta: { title: "Create tournament" },
        },
        {
          path: "tournaments/:id",
          name: "admin-tournament",
          component: () => import("@/pages/admin/AdminTournamentPage.vue"),
          props: true,
          meta: { title: "Manage tournament" },
        },
        {
          path: "engines",
          name: "admin-engines",
          component: () => import("@/pages/admin/EnginesPage.vue"),
          meta: { title: "Engines" },
        },
        {
          path: "engines/new",
          name: "admin-engine-new",
          component: () => import("@/pages/admin/EngineFormPage.vue"),
          meta: { title: "Register engine" },
        },
        {
          path: "engines/queue",
          name: "admin-engine-queue",
          component: () => import("@/pages/admin/EngineQueuePage.vue"),
          meta: { title: "Engine queue" },
        },
        {
          path: "control",
          name: "admin-control",
          component: () => import("@/pages/admin/ControlPage.vue"),
          meta: { title: "Cope Control" },
        },
        {
          path: "engines/:id",
          name: "admin-engine",
          component: () => import("@/pages/admin/EngineFormPage.vue"),
          props: true,
          meta: { title: "Engine" },
        },
        {
          path: "engines/:id/versions/new",
          name: "admin-engine-version-new",
          component: () => import("@/pages/admin/EngineVersionCreatePage.vue"),
          props: true,
          meta: { title: "New engine version" },
        },
        {
          path: "badges",
          name: "admin-badges",
          component: () => import("@/pages/admin/BadgesPage.vue"),
          meta: { title: "Badges" },
        },
        {
          path: "badges/new",
          name: "admin-badge-new",
          component: () => import("@/pages/admin/BadgeFormPage.vue"),
          meta: { title: "Create badge" },
        },
        {
          path: "badges/:id",
          name: "admin-badge",
          component: () => import("@/pages/admin/BadgeFormPage.vue"),
          props: true,
          meta: { title: "Badge" },
        },
        {
          path: "engine-versions/:versionId",
          name: "admin-engine-version",
          component: () => import("@/pages/admin/EngineVersionPage.vue"),
          props: true,
          meta: { title: "Engine version" },
        },
        {
          path: "openings",
          name: "admin-openings",
          component: () => import("@/pages/admin/OpeningSuitesPage.vue"),
          meta: { title: "Opening suites" },
        },
        {
          path: "openings/new",
          name: "admin-opening-new",
          component: () => import("@/pages/admin/OpeningSuiteFormPage.vue"),
          meta: { title: "Create opening suite" },
        },
        {
          path: "openings/:id",
          name: "admin-opening-edit",
          component: () => import("@/pages/admin/OpeningSuiteFormPage.vue"),
          props: true,
          meta: { title: "Edit opening suite" },
        },
        {
          path: "workers",
          name: "admin-workers",
          component: () => import("@/pages/admin/WorkersPage.vue"),
          meta: { title: "Workers" },
        },
        {
          path: "workers/:id",
          name: "admin-worker",
          component: () => import("@/pages/admin/WorkerPage.vue"),
          props: true,
          meta: { title: "Worker" },
        },
        {
          path: "tools",
          name: "admin-tools",
          component: () => import("@/pages/admin/ToolsPage.vue"),
          meta: { title: "Tools" },
        },
        {
          path: "tools/who-has-this",
          name: "admin-tool-who-has-this",
          component: () => import("@/pages/admin/WhoHasThisPage.vue"),
          meta: { title: "Who Has This" },
        },
        {
          path: "tools/puzzle-suite-manager",
          name: "admin-tool-puzzle-suite-manager",
          component: () => import("@/pages/admin/PuzzleSuiteManagerPage.vue"),
          meta: { title: "Puzzle Suite Manager" },
        },
        {
          path: "tools/invalidate-engine-games",
          name: "admin-tool-invalidate-engine-games",
          component: () => import("@/pages/admin/InvalidateEngineGamesPage.vue"),
          meta: { title: "Invalidate engine games" },
        },
        {
          path: "tools/tournament-creator",
          name: "admin-tool-tournament-creator",
          component: () => import("@/pages/admin/TournamentCreatorPage.vue"),
          meta: { title: "Tournament creator" },
        },
        {
          path: "tools/clone-environment",
          name: "admin-tool-clone-environment",
          component: () => import("@/pages/admin/CloneEnvironmentPage.vue"),
          meta: { title: "Clone environment" },
        },
        {
          path: "updates",
          name: "admin-updates",
          component: () => import("@/pages/admin/DeploymentsPage.vue"),
          meta: { title: "Release center" },
        },
        {
          path: "chat",
          name: "admin-chat",
          component: () => import("@/pages/admin/ChatAdminPage.vue"),
          meta: { title: "Chat moderation" },
        },
        {
          path: "settings",
          name: "admin-settings",
          component: () => import("@/pages/admin/SettingsPage.vue"),
          meta: { title: "Settings" },
        },
      ],
    },
  ],
  scrollBehavior(to, from, savedPosition) {
    if (savedPosition) return savedPosition;
    if (to.hash) {
      return {
        el: to.hash,
        behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
      };
    }
    if (to.path === from.path) return false;
    return { top: 0 };
  },
});

const assetReloadKey = "cope:stale-asset-reload";

function reloadForStaleAsset() {
  if (sessionStorage.getItem(assetReloadKey) === window.location.href) return;
  sessionStorage.setItem(assetReloadKey, window.location.href);
  window.location.reload();
}

window.addEventListener("vite:preloadError", (event) => {
  event.preventDefault();
  reloadForStaleAsset();
});

router.onError((error) => {
  const message = error instanceof Error ? error.message : String(error);
  if (/dynamically imported module|module script failed/i.test(message)) {
    reloadForStaleAsset();
  }
});

router.beforeEach(async (to) => {
  const session = useSessionStore();
  if (!session.initialized) await session.bootstrap();

  if (to.meta.requiresAdmin && !session.authenticated) {
    return {
      name: "admin-login",
      query: { redirect: to.fullPath },
    };
  }

  if (to.meta.requiresPlatformAccess && session.session?.privatise_platform && !session.authenticated) {
    return {
      name: "admin-login",
      query: { redirect: to.fullPath },
    };
  }

  if (to.meta.guestOnly && session.authenticated) return { name: "admin-dashboard" };
  if (to.meta.requiresPlatformAccess) return (await resolvePublicUrl(to)) ?? true;
  return true;
});

router.afterEach((to) => {
  sessionStorage.removeItem(assetReloadKey);
  document.title = to.meta.title ? `${to.meta.title} | COPE Chess` : "COPE Chess";
});

export default router;
