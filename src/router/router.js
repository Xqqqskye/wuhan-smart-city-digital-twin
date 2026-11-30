import { createRouter, createWebHistory } from 'vue-router';

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      name: 'PlatformPage',
      path: '/platform',
      component: () => import('@/pages/PlatformPage.vue'),
      meta: { title: '武汉城市智能体' },
    },
    { path: '/', redirect: '/platform' },
    { path: '/:pathMatch(.*)*', redirect: '/platform' },
  ],
});

router.afterEach((to) => {
  document.title = to.meta.title || '武汉市智慧城市平台';
});

export default router;
