<script setup>
import { computed, reactive, ref } from 'vue';
import AppIcon from './AppIcon.vue';

const emit = defineEmits(['close', 'focus-candidate', 'ask-about-siting']);

const DEFAULT_HUBS = [
  '光谷软件园', '徐东商圈', '沌口经开永旺', '王家湾',
  '光谷广场', '楚河汉街', '汉口江汉路', '武汉站杨春湖'
];

const form = reactive({
  scenario: 'ev_charging',
  candidates: ['光谷软件园', '徐东商圈', '沌口经开永旺'],
  customCandidate: '',
  maxBudgetWan: 150,
  maxPaybackMonths: 32,
  exclusionRadiusM: 500,
  maxCompetitorsInRadius: 8,
  gunCount: 12,
  powerKw: 120,
  storeAreaSqm: 45,
  isochroneMinutes: 10
});

// Clean 3-tab workspace: 'config' | 'ranking' | 'roi'
const activeTab = ref('config');
const loading = ref(false);
const hitlBusy = ref(false);
const errorMsg = ref('');
const report = ref(null);
const selectedId = ref('');

const hitlForm = reactive({
  monthlyRentPerUnit: '',
  gridUpgradeCostWan: '',
  dailyOutput: '',
  reviewerNote: ''
});

// Always bind rendered report units to the report's actual scenario, never stale form state
const reportScenario = computed(() => report.value?.scenario || form.scenario);

const selectedCandidate = computed(() => {
  const list = report.value?.candidates || [];
  return list.find(c => c.id === selectedId.value) || list[0] || null;
});

function switchScenario(sc) {
  form.scenario = sc;
  if (sc === 'ev_charging') {
    form.candidates = ['光谷软件园', '徐东商圈', '沌口经开永旺'];
    form.maxBudgetWan = 150;
    form.maxPaybackMonths = 32;
    form.exclusionRadiusM = 500;
    form.maxCompetitorsInRadius = 8;
    form.gunCount = 12;
  } else {
    form.candidates = ['光谷软件园', '楚河汉街', '王家湾'];
    form.maxBudgetWan = 55;
    form.maxPaybackMonths = 20;
    form.exclusionRadiusM = 500;
    form.maxCompetitorsInRadius = 10;
    form.storeAreaSqm = 45;
  }
  activeTab.value = 'config';
}

function toggleHub(hub) {
  const idx = form.candidates.indexOf(hub);
  if (idx >= 0) {
    if (form.candidates.length > 1) form.candidates.splice(idx, 1);
  } else if (form.candidates.length < 5) {
    form.candidates.push(hub);
  }
}

function addCustomHub() {
  const val = form.customCandidate.trim();
  if (!val || form.candidates.includes(val) || form.candidates.length >= 5) return;
  form.candidates.push(val);
  form.customCandidate = '';
}

function emitCandidateOverlay(cand, openRoiTab = false) {
  if (!cand) return;
  selectedId.value = cand.id;
  hitlForm.monthlyRentPerUnit = '';
  hitlForm.gridUpgradeCostWan = '';
  hitlForm.dailyOutput = '';
  emit('focus-candidate', cand);
  if (openRoiTab) activeTab.value = 'roi';
}

function formatTierOutput(tier) {
  if (!tier) return '-';
  if (reportScenario.value === 'ev_charging') {
    return tier.dailyKwhPerGun != null ? `${tier.dailyKwhPerGun}度` : '-';
  }
  return tier.dailyCups != null ? `${tier.dailyCups}杯` : '-';
}

async function runEvaluate(overridePatch = null) {
  if (overridePatch && typeof overridePatch === 'object') {
    Object.assign(form, overridePatch);
  }
  loading.value = true;
  errorMsg.value = '';
  try {
    const resp = await fetch('/api/siting/evaluate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        scenario: form.scenario,
        candidates: form.candidates,
        maxBudgetWan: Number(form.maxBudgetWan),
        maxPaybackMonths: Number(form.maxPaybackMonths),
        exclusionRadiusM: Number(form.exclusionRadiusM),
        maxCompetitorsInRadius: Number(form.maxCompetitorsInRadius),
        isochroneMinutes: Number(form.isochroneMinutes),
        gunCount: Number(form.gunCount),
        powerKw: Number(form.powerKw),
        storeAreaSqm: Number(form.storeAreaSqm)
      })
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      throw new Error(data.detail || data.error || '选址评估失败');
    }
    report.value = data;
    activeTab.value = 'ranking';
    const top = data.candidates?.[0];
    if (top) emitCandidateOverlay(top, false);
    return data;
  } catch (err) {
    errorMsg.value = err?.message || '请求选址引擎失败';
    return null;
  } finally {
    loading.value = false;
  }
}

async function runFromAssistant(args = {}) {
  if (args.scenario === 'coffee_retail' || args.scenario === 'ev_charging') {
    switchScenario(args.scenario);
  }
  if (Array.isArray(args.candidates) && args.candidates.length) {
    form.candidates = args.candidates.slice(0, 5);
  }
  if (args.maxBudgetWan != null) form.maxBudgetWan = Number(args.maxBudgetWan);
  if (args.maxPaybackMonths != null) form.maxPaybackMonths = Number(args.maxPaybackMonths);
  if (args.exclusionRadiusM != null) form.exclusionRadiusM = Number(args.exclusionRadiusM);
  if (args.maxCompetitorsInRadius != null) form.maxCompetitorsInRadius = Number(args.maxCompetitorsInRadius);
  if (args.gunCount != null) form.gunCount = Number(args.gunCount);
  if (args.storeAreaSqm != null) form.storeAreaSqm = Number(args.storeAreaSqm);
  return runEvaluate();
}

async function submitHitl(action) {
  if (!report.value?.threadId || !selectedCandidate.value) return;
  hitlBusy.value = true;
  errorMsg.value = '';
  const overrides = {};
  if (hitlForm.monthlyRentPerUnit !== '' && hitlForm.monthlyRentPerUnit !== null) {
    overrides.monthlyRentPerUnit = Number(hitlForm.monthlyRentPerUnit);
  }
  if (reportScenario.value === 'ev_charging' && hitlForm.gridUpgradeCostWan !== '' && hitlForm.gridUpgradeCostWan !== null) {
    overrides.gridUpgradeCostWan = Number(hitlForm.gridUpgradeCostWan);
  }
  if (hitlForm.dailyOutput !== '' && hitlForm.dailyOutput !== null) {
    if (reportScenario.value === 'ev_charging') overrides.dailyKwhPerGun = Number(hitlForm.dailyOutput);
    else overrides.dailyCups = Number(hitlForm.dailyOutput);
  }

  try {
    const resp = await fetch('/api/siting/hitl', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        threadId: report.value.threadId,
        action,
        candidateId: selectedCandidate.value.id,
        reviewerNote: hitlForm.reviewerNote,
        overrides
      })
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) throw new Error(data.detail || 'HITL 审批更新失败');
    report.value = data;
    const updated = data.candidates?.find(c => c.id === selectedCandidate.value?.id) || data.candidates?.[0];
    if (updated) emit('focus-candidate', updated);
  } catch (err) {
    errorMsg.value = err?.message || '审批操作失败';
  } finally {
    hitlBusy.value = false;
  }
}

async function handleRollback(checkpointId) {
  if (!report.value?.threadId || !checkpointId) return;
  hitlBusy.value = true;
  errorMsg.value = '';
  try {
    const resp = await fetch('/api/siting/rollback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ threadId: report.value.threadId, checkpointId })
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) throw new Error(data.detail || 'Checkpoint 回滚失败');
    report.value = data;
    const top = data.candidates?.[0];
    if (top) emitCandidateOverlay(top, false);
  } catch (err) {
    errorMsg.value = err?.message || '回滚失败';
  } finally {
    hitlBusy.value = false;
  }
}

function getContext() {
  if (!report.value) return null;
  return {
    threadId: report.value.threadId,
    scenario: report.value.scenario,
    decisionMode: report.value.verdict?.decisionMode,
    hitlStatus: report.value.hitl?.status,
    candidates: (report.value.candidates || []).map(c => ({
      rank: c.rank,
      name: c.name,
      score: c.compositeScore,
      capexWan: c.financial.totalCapexWan,
      paybackMonths: c.financial.tiers.neutral.paybackMonths,
      passed: c.allHardConstraintsPassed
    }))
  };
}

defineExpose({ runFromAssistant, runEvaluate, getContext });
</script>

<template>
  <section class="siting-panel" aria-label="B端空间选址与投资决策工作台">
    <header class="siting-header">
      <div class="siting-icon"><AppIcon name="bolt" :size="16" /></div>
      <div class="siting-title-wrap">
        <h2>空间选址与投资决策</h2>
        <p>{{ report ? `${reportScenario === 'ev_charging' ? '新能源超充站' : '连锁茶饮/咖啡'} · ${report.elapsedMs}ms` : '高德实时勘察 · 确定性 ROI · HITL 审批' }}</p>
      </div>
      <button type="button" class="siting-close" aria-label="关闭选址工作台" @click="emit('close')">
        <AppIcon name="close" :size="16" />
      </button>
    </header>

    <!-- Spacious 3-Tab Navigation -->
    <nav class="studio-tabs" role="tablist" aria-label="选址工作台视图切换">
      <button type="button" role="tab" :class="{ active: activeTab === 'config' }" @click="activeTab = 'config'">
        1. 参数配置
      </button>
      <button type="button" role="tab" :disabled="!report" :class="{ active: activeTab === 'ranking' }" @click="activeTab = 'ranking'">
        2. 选址榜单<em v-if="report">({{ report.candidates.length }})</em>
      </button>
      <button type="button" role="tab" :disabled="!report" :class="{ active: activeTab === 'roi' }" @click="activeTab = 'roi'">
        3. ROI 与踏勘
      </button>
    </nav>

    <div class="siting-body">
      <p v-if="errorMsg" class="siting-error">{{ errorMsg }}</p>

      <!-- TAB 1: CONFIG -->
      <template v-if="activeTab === 'config'">
        <div class="scenario-tabs">
          <button type="button" :class="{ active: form.scenario === 'ev_charging' }" @click="switchScenario('ev_charging')">
            ⚡ 新能源超充站
          </button>
          <button type="button" :class="{ active: form.scenario === 'coffee_retail' }" @click="switchScenario('coffee_retail')">
            ☕ 连锁茶饮 / 咖啡
          </button>
        </div>

        <div class="section-block">
          <div class="block-label">候选武汉板块（已选 {{ form.candidates.length }}/5）</div>
          <div class="hub-chips">
            <button
              v-for="hub in DEFAULT_HUBS"
              :key="hub"
              type="button"
              class="hub-chip"
              :class="{ selected: form.candidates.includes(hub) }"
              @click="toggleHub(hub)"
            >
              {{ hub }}
            </button>
          </div>
          <div class="custom-hub-row">
            <input v-model="form.customCandidate" type="text" placeholder="输入自定义武汉选址（如：青山印象城）" @keyup.enter="addCustomHub" />
            <button type="button" :disabled="!form.customCandidate.trim() || form.candidates.length >= 5" @click="addCustomHub">添加</button>
          </div>
        </div>

        <div class="section-block">
          <div class="block-label">业务硬约束（不达标触发无解门控）</div>
          <div class="constraint-grid">
            <label>
              <span>总投资上限 (万)</span>
              <input v-model.number="form.maxBudgetWan" type="number" min="5" max="2000" step="5" />
            </label>
            <label>
              <span>回本上限 (月)</span>
              <input v-model.number="form.maxPaybackMonths" type="number" min="3" max="120" step="1" />
            </label>
            <label>
              <span>排斥半径 (m)</span>
              <input v-model.number="form.exclusionRadiusM" type="number" min="200" max="2000" step="100" />
            </label>
            <label>
              <span>竞品上限 (个)</span>
              <input v-model.number="form.maxCompetitorsInRadius" type="number" min="0" max="30" step="1" />
            </label>
            <label v-if="form.scenario === 'ev_charging'">
              <span>建站规模 (枪)</span>
              <input v-model.number="form.gunCount" type="number" min="4" max="40" step="2" />
            </label>
            <label v-else>
              <span>门店面积 (㎡)</span>
              <input v-model.number="form.storeAreaSqm" type="number" min="15" max="200" step="5" />
            </label>
            <label>
              <span>等时圈 (分钟)</span>
              <input v-model.number="form.isochroneMinutes" type="number" min="5" max="25" step="5" />
            </label>
          </div>
        </div>

        <button type="button" class="run-eval-btn" :disabled="loading || !form.candidates.length" @click="runEvaluate()">
          {{ loading ? '正在并发勘察高德空间图层与精算 ROI…' : '执行实时空间勘察与 ROI 精算' }}
        </button>

        <p class="config-hint">
          系统将并发拉取高德实时竞品、停车场/商圈载体、写字楼与住宅密度，结合武汉官方电价/坪租口径输出确定性三档 ROI 与 3D 地图辐射圈。
        </p>
      </template>

      <!-- TAB 2: RANKING & TRI-STATE VERDICT -->
      <template v-else-if="activeTab === 'ranking' && report">
        <div v-if="report.orchestration" class="orch-strip">
          <span>并行隔离 Subagent ×{{ report.orchestration.subagentCount }}</span>
          <span>上下文噪音 <b>-{{ report.orchestration.contextIsolationSavingsPct }}%</b></span>
          <span>{{ report.orchestration.rawSubagentTokensTotal }}→{{ report.orchestration.orchestratorBriefTokensTotal }} tok</span>
        </div>

        <div class="verdict-banner" :class="report.verdict.decisionMode">
          <div class="verdict-top">
            <span class="verdict-badge">{{ report.verdict.badge }}</span>
            <span class="verdict-meta">{{ report.hitl?.status === 'approved' ? '已立项归档' : '待人工审批' }}</span>
          </div>
          <p class="verdict-headline">{{ report.verdict.headline }}</p>

          <ul v-if="report.verdict.conflictSummary?.length" class="conflict-list">
            <li v-for="(line, i) in report.verdict.conflictSummary" :key="i">{{ line }}</li>
          </ul>
          <div v-if="report.verdict.relaxationOptions?.length" class="relax-row">
            <button
              v-for="(opt, i) in report.verdict.relaxationOptions"
              :key="i"
              type="button"
              class="relax-btn"
              :disabled="loading"
              @click="runEvaluate(opt.patch)"
            >
              一键松弛：{{ opt.label }}
            </button>
          </div>
        </div>

        <div class="section-block">
          <div class="block-label">候选排名（点选定位 3D 地图，点右侧查看精算）</div>
          <div class="cand-list">
            <div
              v-for="cand in report.candidates"
              :key="cand.id"
              class="cand-card"
              :class="{ active: selectedCandidate?.id === cand.id, failed: !cand.allHardConstraintsPassed }"
              @click="emitCandidateOverlay(cand, false)"
            >
              <div class="cand-head">
                <div class="cand-title">
                  <span class="rank-num">#{{ cand.rank }}</span>
                  <strong>{{ cand.name }}</strong>
                  <small>{{ cand.district }}</small>
                </div>
                <div class="cand-score-wrap">
                  <span class="gate-pill" :class="cand.allHardConstraintsPassed ? 'ok' : 'fail'">
                    {{ cand.allHardConstraintsPassed ? '达标' : `违规${cand.violations.length}` }}
                  </span>
                  <strong class="score-big">{{ cand.compositeScore }}</strong>
                </div>
              </div>

              <div class="cand-kpis">
                <span>总投 <b>¥{{ cand.financial.totalCapexWan }}万</b></span>
                <span>回本 <b>{{ cand.financial.tiers.neutral.paybackMonths ?? '不可行' }}月</b></span>
                <span>{{ cand.spatialMetrics.exclusionRadiusM }}m竞品 <b>{{ cand.spatialMetrics.competitorsInExclusion }}个</b></span>
              </div>

              <div class="dim-bars">
                <span v-for="(lbl, key) in { demand: '需求', competition: '蓝海', accessibility: '可达', hostReadiness: '载体', financial: '财务' }" :key="key" class="dim-mini">
                  <i>{{ lbl }} {{ Math.round(cand.dimensions[key]) }}</i>
                  <b><em :style="{ width: cand.dimensions[key] + '%' }"></em></b>
                </span>
              </div>

              <div class="cand-foot">
                <span class="cand-host-hint" v-if="cand.topHosts?.[0]">最近载体：{{ cand.topHosts[0].name }}</span>
                <button type="button" class="detail-link" @click.stop="emitCandidateOverlay(cand, true)">
                  精算与踏勘 →
                </button>
              </div>
            </div>
          </div>
        </div>

        <button
          type="button"
          class="ask-ai-btn"
          @click="emit('ask-about-siting', `请基于当前选址评估结果，对比 ${report.candidates.map(c => c.name).join('、')} 的竞品压力、财务回本周期和政策优势，给我一份简明的立项决策建议。`)"
        >
          让右侧 AI 专家解读此选址报告
        </button>
      </template>

      <!-- TAB 3: ROI SENSITIVITY + HITL SURVEY + CHECKPOINT -->
      <template v-else-if="activeTab === 'roi' && report && selectedCandidate">
        <!-- Quick Candidate Switcher Pills -->
        <div class="cand-pill-bar">
          <button
            v-for="cand in report.candidates"
            :key="cand.id"
            type="button"
            class="cand-pill"
            :class="{ active: selectedCandidate.id === cand.id }"
            @click="emitCandidateOverlay(cand, false)"
          >
            #{{ cand.rank }} {{ cand.name }}
          </button>
        </div>

        <div class="section-block card-surface">
          <div class="block-label">
            三档财务敏感性精算 · 总投 ¥{{ selectedCandidate.financial.totalCapexWan }}万
          </div>
          <table class="roi-table">
            <thead>
              <tr>
                <th>情景</th>
                <th>{{ reportScenario === 'ev_charging' ? '日单枪' : '日杯量' }}</th>
                <th>月净现金流</th>
                <th>静态回本</th>
                <th>年化ROI</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="tk in ['conservative', 'neutral', 'optimistic']" :key="tk" :class="{ neutral: tk === 'neutral' }">
                <td>{{ selectedCandidate.financial.tiers[tk].label }}</td>
                <td>{{ formatTierOutput(selectedCandidate.financial.tiers[tk]) }}</td>
                <td :class="{ neg: selectedCandidate.financial.tiers[tk].monthlyNetCashflowYuan <= 0 }">
                  ¥{{ Math.round(selectedCandidate.financial.tiers[tk].monthlyNetCashflowYuan).toLocaleString() }}
                </td>
                <td><b>{{ selectedCandidate.financial.tiers[tk].paybackMonths ? selectedCandidate.financial.tiers[tk].paybackMonths + '月' : '无法回本' }}</b></td>
                <td>{{ selectedCandidate.financial.tiers[tk].annualRoiPct }}%</td>
              </tr>
            </tbody>
          </table>

          <div v-if="selectedCandidate.warnings?.length" class="warn-box">
            <div v-for="(w, idx) in selectedCandidate.warnings" :key="idx">⚠ {{ w }}</div>
          </div>

          <div v-if="selectedCandidate.topHosts?.length" class="sub-list">
            <span class="sub-list-title">可落地载体：</span>
            <em v-for="h in selectedCandidate.topHosts.slice(0, 3)" :key="h.id">{{ h.name }}({{ h.distanceM }}m)</em>
          </div>
        </div>

        <div class="hitl-box">
          <div class="block-label">HITL 现场踏勘复核与立项审批</div>
          <ul class="survey-list">
            <li v-for="item in selectedCandidate.surveyChecklist" :key="item.key">☐ {{ item.item }}</li>
          </ul>

          <div class="hitl-inputs" :class="{ two: reportScenario !== 'ev_charging' }">
            <label>
              <span>{{ reportScenario === 'ev_charging' ? '车位月租(元)' : '商业坪租(元/㎡)' }}</span>
              <input v-model="hitlForm.monthlyRentPerUnit" type="number" :placeholder="`参考 ${selectedCandidate.financial.assumptions.monthlyRentPerUnit}`" />
            </label>
            <label v-if="reportScenario === 'ev_charging'">
              <span>增容费(万)</span>
              <input v-model="hitlForm.gridUpgradeCostWan" type="number" :placeholder="`参考 ${selectedCandidate.financial.capexBreakdown.gridUpgradeWan}`" />
            </label>
            <label>
              <span>{{ reportScenario === 'ev_charging' ? '日单枪电量' : '日均杯量' }}</span>
              <input v-model="hitlForm.dailyOutput" type="number" :placeholder="`模型 ${reportScenario === 'ev_charging' ? selectedCandidate.financial.tiers.neutral.dailyKwhPerGun : selectedCandidate.financial.tiers.neutral.dailyCups}`" />
            </label>
          </div>

          <input v-model="hitlForm.reviewerNote" class="note-input" type="text" placeholder="踏勘/立项审批备注（可选，写入审计轨迹）" />

          <div v-if="report.hitl?.lastDiff" class="diff-pill">
            <strong>{{ report.hitl.lastDiff.candidateName }} 踏勘重算：</strong>
            总投 ¥{{ report.hitl.lastDiff.prevCapexWan }}万→¥{{ report.hitl.lastDiff.newCapexWan }}万 · 回本 {{ report.hitl.lastDiff.prevPaybackMonths }}月→{{ report.hitl.lastDiff.newPaybackMonths }}月
          </div>

          <div class="hitl-actions">
            <button type="button" class="btn-recalc" :disabled="hitlBusy" @click="submitHitl('recalculate')">代入重算 ROI</button>
            <button type="button" class="btn-approve" :disabled="hitlBusy" @click="submitHitl('approve')">批准立项</button>
            <button type="button" class="btn-reject" :disabled="hitlBusy" @click="submitHitl('reject')">驳回</button>
          </div>
        </div>

        <details class="policy-details">
          <summary>政策口径溯源（{{ report.policies?.length || 0 }}） · Checkpoint 历史（{{ report.checkpoints?.length || 0 }}）</summary>
          <div v-for="p in report.policies" :key="p.id" class="policy-item">
            <b>{{ p.title }}</b>
            <p>{{ p.summary }}</p>
          </div>
          <div v-if="report.checkpoints?.length" class="cp-list">
            <div v-for="cp in report.checkpoints" :key="cp.checkpointId" class="cp-row">
              <span>{{ cp.metadata?.label || cp.node }} · {{ cp.checkpointId.slice(0, 8) }}</span>
              <button
                v-if="cp.checkpointId !== report.checkpointId"
                type="button"
                class="cp-rollback"
                :disabled="hitlBusy"
                @click="handleRollback(cp.checkpointId)"
              >回滚</button>
              <em v-else class="cp-current">当前</em>
            </div>
          </div>
        </details>
      </template>
    </div>
  </section>
</template>

<style scoped>
.siting-panel {
  position: absolute;
  z-index: 26;
  top: 132px;
  left: 20px;
  bottom: 44px;
  width: 406px;
  max-width: calc(100vw - 40px);
  display: flex;
  flex-direction: column;
  background: rgba(255, 255, 255, 0.97);
  backdrop-filter: blur(14px);
  border: 1px solid rgba(15, 118, 110, 0.18);
  border-radius: 16px;
  box-shadow: 0 14px 36px rgba(15, 23, 42, 0.14);
  color: #0f172a;
  overflow: hidden;
  font-size: 12.5px;
}

.siting-header {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 13px 16px 11px;
  background: linear-gradient(120deg, #f0fdfa 0%, #ffffff 78%);
}

.siting-icon {
  width: 32px;
  height: 32px;
  border-radius: 10px;
  background: #0f766e;
  color: #fff;
  display: grid;
  place-items: center;
  flex: 0 0 auto;
}

.siting-title-wrap { flex: 1; min-width: 0; }
.siting-title-wrap h2 { margin: 0; font-size: 14.5px; font-weight: 700; color: #0f172a; }
.siting-title-wrap p { margin: 2px 0 0; font-size: 11px; color: #64748b; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

.siting-close {
  border: 0;
  background: transparent;
  color: #64748b;
  cursor: pointer;
  padding: 5px;
  border-radius: 7px;
}
.siting-close:hover { background: #f1f5f9; color: #0f172a; }

.studio-tabs {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 4px;
  padding: 0 14px 10px;
  border-bottom: 1px solid #e2e8f0;
  background: #fff;
}
.studio-tabs button {
  border: 0;
  background: #f8fafc;
  color: #475569;
  padding: 7px 6px;
  border-radius: 9px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.15s;
}
.studio-tabs button em { font-style: normal; margin-left: 2px; opacity: 0.85; }
.studio-tabs button.active {
  background: #0f766e;
  color: #fff;
}
.studio-tabs button:disabled {
  opacity: 0.42;
  cursor: not-allowed;
}

.siting-body {
  flex: 1;
  overflow-y: auto;
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 15px;
}

.scenario-tabs {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 6px;
  background: #f1f5f9;
  padding: 4px;
  border-radius: 10px;
}
.scenario-tabs button {
  border: 0;
  background: transparent;
  padding: 8px 10px;
  border-radius: 8px;
  font-size: 12.5px;
  font-weight: 600;
  color: #475569;
  cursor: pointer;
}
.scenario-tabs button.active {
  background: #fff;
  color: #0f766e;
  box-shadow: 0 1px 4px rgba(15, 23, 42, 0.08);
}

.section-block {
  display: flex;
  flex-direction: column;
  gap: 9px;
}

.block-label {
  font-size: 12px;
  font-weight: 700;
  color: #334155;
}

.hub-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
}
.hub-chip {
  border: 1px solid #cbd5e1;
  background: #fff;
  color: #334155;
  padding: 5px 11px;
  border-radius: 999px;
  font-size: 12px;
  cursor: pointer;
  transition: all 0.14s;
}
.hub-chip.selected {
  background: #ccfbf1;
  border-color: #0f766e;
  color: #0f5132;
  font-weight: 600;
}

.custom-hub-row {
  display: flex;
  gap: 8px;
}
.custom-hub-row input {
  flex: 1;
  padding: 8px 10px;
  border: 1px solid #cbd5e1;
  border-radius: 9px;
  font-size: 12px;
}
.custom-hub-row button {
  padding: 8px 14px;
  border: 1px solid #0f766e;
  border-radius: 9px;
  background: #fff;
  color: #0f766e;
  font-weight: 600;
  cursor: pointer;
}
.custom-hub-row button:disabled { opacity: 0.45; cursor: not-allowed; }

.constraint-grid {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 10px;
}
.constraint-grid label {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.constraint-grid span { font-size: 11px; color: #64748b; }
.constraint-grid input {
  width: 100%;
  box-sizing: border-box;
  padding: 7px 9px;
  border: 1px solid #cbd5e1;
  border-radius: 8px;
  font-size: 13px;
  font-family: ui-monospace, monospace;
}

.run-eval-btn {
  padding: 11px 14px;
  border: 0;
  border-radius: 10px;
  background: #0f766e;
  color: #fff;
  font-size: 13px;
  font-weight: 700;
  cursor: pointer;
}
.run-eval-btn:hover:not(:disabled) { background: #0d5e58; }
.run-eval-btn:disabled { opacity: 0.6; cursor: not-allowed; }

.config-hint {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.6;
  color: #64748b;
}

.siting-error {
  margin: 0;
  padding: 9px 12px;
  border-radius: 9px;
  background: #fee2e2;
  color: #991b1b;
  font-size: 12px;
}

.orch-strip {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  padding: 7px 11px;
  border-radius: 9px;
  background: #f0fdfa;
  border: 1px solid #99f6e4;
  color: #115e59;
  font-size: 11px;
  font-family: ui-monospace, monospace;
}
.orch-strip b { color: #0f766e; }

.verdict-banner {
  padding: 12px 14px;
  border-radius: 12px;
  border: 1px solid #cbd5e1;
}
.verdict-banner.approved_candidate { background: #ecfdf5; border-color: #6ee7b7; }
.verdict-banner.needs_tradeoff { background: #fffbeb; border-color: #fcd34d; }
.verdict-banner.unsat { background: #fef2f2; border-color: #fca5a5; }

.verdict-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 6px;
}
.verdict-badge { font-weight: 700; font-size: 12.5px; }
.verdict-meta { font-size: 11px; color: #64748b; }
.verdict-headline { margin: 0; font-size: 12.5px; line-height: 1.55; color: #1e293b; }

.conflict-list {
  margin: 8px 0 0;
  padding-left: 16px;
  font-size: 11.5px;
  line-height: 1.5;
  color: #991b1b;
}
.relax-row {
  margin-top: 10px;
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
}
.relax-btn {
  border: 1px solid #dc2626;
  background: #fff;
  color: #b91c1c;
  padding: 5px 9px;
  border-radius: 7px;
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
}
.relax-btn:hover { background: #fee2e2; }

.cand-list { display: flex; flex-direction: column; gap: 11px; }
.cand-card {
  padding: 12px 14px;
  border-radius: 12px;
  border: 1px solid #e2e8f0;
  background: #f8fafc;
  cursor: pointer;
  transition: all 0.15s;
}
.cand-card:hover { border-color: #0f766e; }
.cand-card.active {
  background: #f0fdfa;
  border-color: #0f766e;
  box-shadow: inset 3px 0 0 #0f766e;
}
.cand-card.failed { border-color: #fecaca; }

.cand-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.cand-title { display: flex; align-items: center; gap: 5px; min-width: 0; }
.rank-num {
  padding: 2px 7px;
  border-radius: 999px;
  background: #0f766e;
  color: #fff;
  font-size: 10.5px;
  font-weight: 700;
}
.cand-title small { color: #64748b; font-size: 11px; }
.cand-score-wrap { display: flex; align-items: center; gap: 7px; flex-shrink: 0; }
.score-big { font-size: 18px; font-family: ui-monospace, monospace; color: #0f766e; }

.gate-pill {
  padding: 2px 7px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 700;
}
.gate-pill.ok { background: #dcfce7; color: #166534; }
.gate-pill.fail { background: #fee2e2; color: #991b1b; }

.cand-kpis {
  margin-top: 9px;
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  color: #475569;
}
.cand-kpis b { color: #0f172a; font-family: ui-monospace, monospace; }

.dim-bars {
  margin-top: 10px;
  display: grid;
  grid-template-columns: repeat(5, 1fr);
  gap: 6px;
}
.dim-mini { display: flex; flex-direction: column; gap: 3px; font-size: 10.5px; color: #64748b; }
.dim-mini i { font-style: normal; white-space: nowrap; }
.dim-mini b { height: 5px; background: #e2e8f0; border-radius: 999px; overflow: hidden; display: block; }
.dim-mini em { display: block; height: 100%; background: #0f766e; }

.cand-foot {
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px solid #e2e8f0;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.cand-host-hint {
  font-size: 11px;
  color: #64748b;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.detail-link {
  border: 0;
  background: transparent;
  color: #0f766e;
  font-size: 12px;
  font-weight: 700;
  cursor: pointer;
  flex-shrink: 0;
  padding: 2px 4px;
}
.detail-link:hover { text-decoration: underline; }

.cand-pill-bar {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.cand-pill {
  border: 1px solid #cbd5e1;
  background: #fff;
  color: #475569;
  padding: 5px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.cand-pill.active {
  background: #0f766e;
  border-color: #0f766e;
  color: #fff;
}

.card-surface {
  padding: 13px 14px;
  border: 1px solid #e2e8f0;
  border-radius: 12px;
  background: #fff;
}

.roi-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
  font-family: ui-monospace, monospace;
}
.roi-table th, .roi-table td {
  padding: 8px 4px;
  border-bottom: 1px solid #f1f5f9;
  text-align: right;
  white-space: nowrap;
}
.roi-table th { font-size: 11px; color: #64748b; font-family: inherit; }
.roi-table th:first-child, .roi-table td:first-child { text-align: left; font-family: inherit; }
.roi-table tr.neutral { background: #f0fdfa; font-weight: 600; }
.roi-table td.neg { color: #dc2626; }

.warn-box {
  padding: 8px 10px;
  border-radius: 9px;
  background: #fffbeb;
  border: 1px solid #fde68a;
  color: #92400e;
  font-size: 11.5px;
  line-height: 1.5;
}

.sub-list {
  font-size: 11.5px;
  color: #475569;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.sub-list-title { font-weight: 600; }
.sub-list em {
  font-style: normal;
  padding: 2px 7px;
  border-radius: 6px;
  background: #eff6ff;
  color: #1d4ed8;
}

.hitl-box {
  padding: 13px 14px;
  border-radius: 12px;
  background: #f8fafc;
  border: 1px dashed #94a3b8;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.survey-list { margin: 0; padding: 0; list-style: none; font-size: 11.5px; line-height: 1.55; color: #334155; }
.survey-list li { margin-bottom: 3px; }
.hitl-inputs { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
.hitl-inputs.two { grid-template-columns: repeat(2, 1fr); }
.hitl-inputs label { display: flex; flex-direction: column; gap: 4px; }
.hitl-inputs span { font-size: 10.5px; color: #64748b; }
.hitl-inputs input, .note-input {
  width: 100%;
  box-sizing: border-box;
  padding: 7px 8px;
  border: 1px solid #cbd5e1;
  border-radius: 7px;
  font-size: 12px;
  background: #fff;
}
.diff-pill {
  padding: 8px 10px;
  border-radius: 8px;
  background: #dbeafe;
  color: #1e40af;
  font-size: 11.5px;
  line-height: 1.5;
}
.hitl-actions { display: grid; grid-template-columns: 1.3fr 1fr 0.7fr; gap: 8px; }
.hitl-actions button {
  padding: 8px 10px;
  border-radius: 8px;
  border: 1px solid transparent;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.btn-recalc { background: #fff; border-color: #0f766e !important; color: #0f766e; }
.btn-approve { background: #0f766e; color: #fff; }
.btn-reject { background: #fee2e2; color: #b91c1c; }

.policy-details {
  padding: 10px 12px;
  border-radius: 10px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  font-size: 11.5px;
  color: #475569;
}
.policy-details summary { cursor: pointer; font-weight: 600; color: #0f766e; }
.policy-item { margin-top: 8px; line-height: 1.5; }
.policy-item p { margin: 2px 0 0; color: #64748b; }
.cp-list { margin-top: 10px; display: flex; flex-direction: column; gap: 5px; }
.cp-row { display: flex; justify-content: space-between; align-items: center; padding: 6px 8px; background: #fff; border-radius: 7px; border: 1px solid #e2e8f0; }
.cp-rollback { border: 1px solid #cbd5e1; background: #fff; color: #334155; font-size: 11px; padding: 3px 8px; border-radius: 6px; cursor: pointer; }
.cp-current { font-style: normal; color: #0f766e; font-weight: 700; font-size: 11px; }

.ask-ai-btn {
  padding: 10px 12px;
  border: 1px solid #0f766e;
  border-radius: 10px;
  background: #f0fdfa;
  color: #0f766e;
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
}
.ask-ai-btn:hover { background: #ccfbf1; }

@media (max-width: 620px) {
  .siting-panel { top: 112px; left: 12px; right: 12px; width: auto; }
}
</style>
