/**
 * judge_parallel.js — 병렬 Judge 워크플로우 (빠름, rate limit 주의)
 *
 * 실행 순서: 모든 items 동시 처리. 각 item은 judges를 순차 실행.
 * 용도: 많은 건수를 빠르게 처리할 때. rate limit 오류 시 judge_seq.js 사용.
 *
 * !! 실행 전 확인 !!
 *   BASE_DIR: 이 프로젝트의 절대 경로
 *   SESSION_DIR_OVERRIDE: 특정 세션 지정 (비워두면 outputs/latest_session.txt 자동 감지)
 *   SAMPLE: true 로 설정하면 1건만 실행 (빠른 테스트용)
 *
 * 저장 구조 (매 항목 즉시 반영 — 중간에 끊겨도 유실 없음):
 *   SESSION/combined_judged.csv — 각 항목 채점 직후 바로 한 줄씩 append (동시 실행 시
 *   append_judge_row.py가 파일 잠금으로 안전하게 처리).
 *   재실행 시 이미 combined_judged.csv에 있는 sort는 자동으로 건너뛴다(재개/resume).
 */

export const meta = {
  name: 'judge-parallel',
  description: '병렬 Judge: for_judge.json + judge_prompts.json 자동 로드, 매 항목 즉시 저장/재개 가능',
  phases: [
    { title: 'Load' },
    { title: 'Judge' },
    { title: 'Commentary' },
  ],
}

// ── 설정 ─────────────────────────────────────────────────────────────────────
const BASE_DIR = "/Users/noey/Documents/ZF_evaluation"
const SESSION_DIR_OVERRIDE = ""   // 비워두면 outputs/latest_session.txt 자동 감지
const SAMPLE = false              // true: 1건만 실행 (테스트용)
// ─────────────────────────────────────────────────────────────────────────────

function parseJson(text) {
  if (!text) return {}
  const s = text.indexOf('{')
  if (s === -1) return {}
  let e = text.lastIndexOf('}')
  while (e > s) {
    try { return JSON.parse(text.slice(s, e + 1)) }
    catch (_) { e = text.lastIndexOf('}', e - 1) }
  }
  return {}
}

// 도메인 무관 범용 프롬프트(정답지 비교/총평 생성/속도 총평 생성)는 judge_prompts/*.py
// 도메인 기준과 별개로 eval_method_prompts/data.json에서 관리한다 (웹 UI "평가방식 프롬프트
// 관리"에서 편집 가능). 긴 프롬프트 본문을 모델이 relay(재생성해 반환)하다 오타로 깨지는
// 문제를 피하기 위해, judge_prompts.json의 rubric과 마찬가지로 실제 사용하는 그 자리에서
// Bash로 직접 읽어 지침으로 삼도록 한다 — withSystemFromFile과 동일한 패턴.
function withEvalPromptFromFile(key, userContent) {
  return `Bash 도구로 먼저 아래를 실행해 시스템 지침을 확인하십시오. 지침 내용 자체를 답변에 옮기지 말고, 지침을 따라 작업만 수행한 뒤 지침이 요구하는 JSON 형식으로만 답하십시오.\npython3 -c "import json; d=json.load(open('${BASE_DIR}/eval_method_prompts/data.json')); print([p['system'] for p in d['prompts'] if p['key']=='${key}'][0])"\n\n${userContent}`
}

// ── Load ─────────────────────────────────────────────────────────────────────
phase('Load')

let SESSION_DIR = SESSION_DIR_OVERRIDE
if (!SESSION_DIR) {
  const ptrText = await agent(
    `Read 도구만 사용. 파일 ${BASE_DIR}/outputs/latest_session.txt 전체 내용 그대로 반환. 설명 추가 금지.`,
    { label: 'detect-session', model: 'haiku', effort: 'low' }
  )
  // 에이전트 응답 뒤에 <system-reminder> 등 프레임워크 문구가 덧붙는 경우가 있어
  // 마지막 줄을 그대로 쓰면 엉뚱한 경로가 된다. '<'로 시작하지 않는 첫 번째 줄만 채택.
  SESSION_DIR = ptrText.trim().split('\n').map(l => l.trim()).find(l => l && !l.startsWith('<'))
  if (!SESSION_DIR) throw new Error(`세션 경로를 인식할 수 없습니다. 원본 응답: ${ptrText.slice(0, 200)}`)
}
log(`세션: ${SESSION_DIR}`)

// for_judge.json / judge_prompts.json은 대형 파일이므로 Bash+Python으로 필요한
// 부분만 추출한다. 중요: judge system 프롬프트 "본문 텍스트"는 여기서 절대
// relay(에이전트가 생성해 반환)하지 않는다 — 수천 자에 달하는 긴 텍스트를 모델이
// 그대로 되돌려주는 과정에서 간혹 오타/재타이핑으로 내용이 깨지는 문제가 있었다.
// key/weight 같은 작은 메타데이터만 여기서 미리 읽고, system 본문은 실제 채점
// 호출 시점에 그 호출을 수행하는 에이전트가 직접 Bash로 파일에서 읽어 그 자리에서만
// 사용하도록 한다 (모델이 읽은 내용을 따르기만 하면 되고 재생성해 반환할 필요가 없다).
// sorts 목록도 함께 뽑아 재개(resume) 판단에 사용한다.
const P_START = '@@@PROMPTS_JSON_START@@@'; const P_END = '@@@PROMPTS_JSON_END@@@'
const [rawMeta, rawPrompts, rawDone] = await parallel([
  () => agent(
    `Use Bash tool only. Run exactly:\npython3 -c "import json; d=json.load(open('${SESSION_DIR}/for_judge.json')); print(json.dumps({'agents':d['agents'],'extra_cols':d.get('extra_cols',[]),'total':len(d['items']),'sorts':[it.get('sort') for it in d['items']]}))"`,
    { label: 'load-meta', model: 'haiku', effort: 'low' }
  ),
  () => agent(
    `Use Bash tool only. Run exactly:\npython3 -c "import json; d=json.load(open('${SESSION_DIR}/judge_prompts.json')); inds=d.get('individual',[]); out={'individual':[{'key':j.get('key',''),'weight':j.get('weight',0),'weights':j.get('weights',{})} for j in inds],'expected_match':bool(d.get('expected_match',False)),'regression_compare':bool(d.get('regression_compare',False)),'hallucination_check':bool(d.get('hallucination_check',False)),'individual_enabled':bool(d.get('individual_enabled',False)),'judge_model':d.get('judge_model','haiku')}; print('${P_START}' + json.dumps(out) + '${P_END}')"`,
    { label: 'load-prompts', model: 'haiku', effort: 'low' }
  ),
  // 이미 combined_judged.csv에 있는 sort는 재실행 시 건너뛴다 (재개/resume).
  () => agent(
    `Use Bash tool only. Run exactly:\npython3 -c "import csv, os, json; p='${SESSION_DIR}/combined_judged.csv'; rows = list(csv.DictReader(open(p, encoding='utf-8-sig'))) if os.path.exists(p) else []; print(json.dumps([r.get('sort','') for r in rows]))"`,
    { label: 'load-done', model: 'haiku', effort: 'low' }
  ),
])

const fileMeta    = parseJson(rawMeta)
const agentLabels = fileMeta.agents     || []
const extraCols   = fileMeta.extra_cols || []
const itemSorts   = fileMeta.sorts      || []
const TOTAL       = SAMPLE ? 1 : (fileMeta.total || 0)

const sd0 = rawDone.indexOf('['); const sd1 = rawDone.lastIndexOf(']')
const DONE_SORTS = new Set((sd0 >= 0 ? JSON.parse(rawDone.slice(sd0, sd1 + 1)) : []).map(String))
if (DONE_SORTS.size) log(`재개: 이미 완료된 ${DONE_SORTS.size}건은 건너뜁니다.`)

function extractBetween(text, startMarker, endMarker, what) {
  const s = text.indexOf(startMarker)
  const e = text.indexOf(endMarker)
  if (s === -1 || e === -1 || e <= s) {
    throw new Error(`${what} 추출 실패 — 구분자를 찾을 수 없습니다 (응답이 잘렸을 수 있음). 원본(앞 300자): ${text.slice(0, 300)}`)
  }
  return text.slice(s + startMarker.length, e)
}

const prompts        = JSON.parse(extractBetween(rawPrompts, P_START, P_END, 'PROMPTS'))
const JUDGES         = prompts.individual || []
const EXPECTED_MATCH_ENABLED = !!prompts.expected_match
const REGRESSION_COMPARE_ENABLED = !!prompts.regression_compare
const HALLUCINATION_CHECK_ENABLED = !!prompts.hallucination_check
// "답변 품질 평가(individual)"를 실제로 선택했는지 — judge_set은 compare/
// regression_compare 때문에 선택돼 있을 수 있으므로(JUDGES가 비어있지 않을 수 있음),
// JUDGES 존재 여부가 아니라 이 플래그로만 individual 채점 실행 여부를 결정한다.
const INDIVIDUAL_ENABLED = !!prompts.individual_enabled
// 실제 채점(judge) 호출에만 적용 — 메타데이터 추출용 유틸리티 호출은 그대로 haiku 사용
const JUDGE_MODEL = prompts.judge_model || 'haiku'

// judge_prompts.json의 individual[idx]/compare[0] system 필드를 "그 자리에서" Bash로
// 읽어 지침으로 삼되, 지침 자체는 출력하지 말고 평가 결과 JSON만 답하라고 지시한다.
function withSystemFromFile(pyExpr, userContent) {
  return `Bash 도구로 먼저 아래를 실행해 시스템 지침을 확인하십시오. 지침 내용 자체를 답변에 옮기지 말고, 지침을 따라 평가만 수행한 뒤 지침이 요구하는 JSON 형식으로만 답하십시오.\npython3 -c "import json; d=json.load(open('${SESSION_DIR}/judge_prompts.json')); print(${pyExpr})"\n\n${userContent}`
}
const INDIVIDUAL_PY = (idx) => `d['individual'][${idx}]['system']`
const COMPARE_PY = `(d.get('compare') or [{}])[0].get('system','')`

const isV2       = JUDGES.length > 0 && JUDGES[0].weights !== undefined
const scoreKeys  = INDIVIDUAL_ENABLED
  ? (isV2 ? Object.keys(JUDGES[0].weights) : JUDGES.map(j => j.key))
  : []

// 선택하지 않은 평가방식의 컬럼이 combined_judged.csv에 빈 값으로라도 남지 않도록,
// compare도 expected_match/regression_compare와 동일하게 조건부로만 포함한다.
const COMPARE_ENABLED = agentLabels.length > 1
const FIELDNAMES = [
  'sort', 'query', 'expected',
  ...extraCols,
  ...agentLabels.flatMap(l => [l, `${l}_tools`]),
  ...(INDIVIDUAL_ENABLED ? ['weighted_total'] : []),
  ...scoreKeys.flatMap(k => [`${k}_score`, `${k}_comment`]),
  ...(COMPARE_ENABLED ? ['compare_winner', 'compare_analysis'] : []),
  ...(EXPECTED_MATCH_ENABLED ? ['expected_match_score', 'expected_match_comment'] : []),
  ...(REGRESSION_COMPARE_ENABLED ? ['prev_compare_winner', 'prev_compare_analysis'] : []),
  ...(HALLUCINATION_CHECK_ENABLED ? ['hallucination_score', 'hallucination_comment', 'hallucination_reference'] : []),
  // 할루시네이션 채점의 근거였던 도구 조회 원문 — 결과 파일만 봐도 왜 그렇게
  // 채점됐는지 검증할 수 있도록 남긴다(append_judge_row.py가 for_judge.json에서
  // 직접 채워 넣는다).
  ...(HALLUCINATION_CHECK_ENABLED ? agentLabels.map(l => `${l}_tool_results`) : []),
  // 각 서브에이전트(팀리더 등)가 자신의 작업을 마치며 낸 요약문 — 도구 원문과는
  // 별개로 언제나 결과 파일에 남긴다(append_judge_row.py가 for_judge.json에서
  // 직접 채워 넣는다).
  ...agentLabels.map(l => `${l}_subagent_responses`),
]
const FIELDS_ARG = FIELDNAMES.join(',')

log(`items: ${TOTAL} | agents: ${agentLabels.join(', ')}${INDIVIDUAL_ENABLED ? ` | judges: ${isV2 ? 'v2(통합)' : `v1(${JUDGES.length}개)`}` : ' | 답변 품질 평가 미선택'}${EXPECTED_MATCH_ENABLED ? ' | +정답지 비교' : ''}${REGRESSION_COMPARE_ENABLED ? ' | +이전응답 비교' : ''}${HALLUCINATION_CHECK_ENABLED ? ' | +할루시네이션' : ''}`)

// ── Judge (parallel items) ────────────────────────────────────────────────────
phase('Judge')

const results = await parallel(
  Array.from({ length: TOTAL }, (_, i) => async () => {
    if (DONE_SORTS.has(String(itemSorts[i]))) {
      return null // 이미 combined_judged.csv에 있는 항목 — 재호출 없이 건너뜀
    }

    // 항목별 Bash+Python 추출 (for_judge.json 전체 반환 대신). {label}_tool_results,
    // {label}_subagent_responses는 항목당 수십KB에 달할 수 있어 여기서 relay(에이전트가
    // 그대로 되돌려줌)하면 응답이 잘리거나 요약돼 item 전체가 깨진다 — 그래서 값 자체는
    // 빼고 있는지 여부(boolean)만 받아온다. 실제 내용은 필요한 시점에 그 자리에서
    // 직접 Bash로 읽는다(아래 HALLUCINATION_CHECK_ENABLED 블록, append_judge_row.py).
    const rawItem = await agent(
      `Use Bash tool only. Run exactly:\npython3 -c "import json; items=json.load(open('${SESSION_DIR}/for_judge.json'))['items']; it=dict(items[${i}]); flags={k: bool(it.pop(k)) for k in list(it.keys()) if k.endswith('_tool_results') or k.endswith('_subagent_responses')}; it['_tool_results_present']=flags; print(json.dumps(it))"`,
      { label: `read-${i + 1}`, phase: 'Judge', model: 'haiku', effort: 'low' }
    )
    const item = parseJson(rawItem)

    const primaryLabel = agentLabels[0]
    const userInd = [
      `[사용자 질의]\n${item.query}`,
      `[에이전트 응답]\n${item[primaryLabel] || ''}`,
      ...(item.expected ? [`[기대 정답 (참고용)]\n${item.expected}`] : []),
    ].join('\n\n')

    const agentBlocks = agentLabels
      .map(l => `[에이전트: ${l}]\n응답:\n${item[l] || ''}\n사용 도구: ${item[`${l}_tools`] || '없음'}`)
      .join('\n\n')
    const userCmp = `[사용자 질의]\n${item.query}\n\n${agentBlocks}`

    // judgeFields = judge가 "새로 만들어낸" 값만 담는다 (query/응답 원문/이전 응답 등은
    // combined_judged.csv에 append할 때 for_judge.json에서 직접 읽으므로 여기 포함하지
    // 않는다 — 에이전트가 다시 타이핑해야 하는 내용을 최소화해 손상 위험을 줄인다).
    const judgeFields = {}

    let weighted = 0

    // compare(에이전트 간 비교)는 실제 비교 대상(2개 이상의 에이전트)이 있을 때만
    // 의미가 있다. 에이전트가 1개뿐이면 이 호출 자체를 건너뛴다.
    const doCompare = agentLabels.length > 1

    // "답변 품질 평가(individual)"를 선택 안 했으면 이 블록 전체(통합/개별 채점 API
    // 호출)를 건너뛴다 — judge_set이 있어도(compare 때문에 선택됐을 수 있음) individual
    // 채점을 강제로 돌리지 않는다. compare는 doCompare만으로 독립적으로 실행된다.
    if (INDIVIDUAL_ENABLED && isV2) {
      // ── v2: 통합 judge (+ 에이전트 2개 이상일 때만 compare 병렬) ────────────
      const calls = [
        () => agent(withSystemFromFile(INDIVIDUAL_PY(0), `User: ${userInd}`), {
          label: `${i + 1}-unified`, phase: 'Judge', model: JUDGE_MODEL, effort: 'low',
        }),
      ]
      if (doCompare) {
        calls.push(() => agent(withSystemFromFile(COMPARE_PY, `User: ${userCmp}`), {
          label: `${i + 1}-compare`, phase: 'Judge', model: JUDGE_MODEL, effort: 'low',
        }))
      }
      const [rawUnified, rawCmp] = await parallel(calls)

      const judgeResult = parseJson(rawUnified)
      const cmpResult   = doCompare ? parseJson(rawCmp) : {}

      let ws = 0, totalW = 0
      for (const [key, weight] of Object.entries(JUDGES[0].weights)) {
        const d     = judgeResult[key] || {}
        const score = d.score
        judgeFields[`${key}_score`]   = score
        judgeFields[`${key}_comment`] = d.comment || ''
        if (score !== null && score !== undefined && score !== '') {
          ws += Number(score) * weight
          totalW += weight
        }
      }
      weighted = totalW > 0 ? Math.round(ws * 100 / totalW) / 100 : 0

      judgeFields.compare_winner   = doCompare ? (cmpResult.winner || '') : ''
      judgeFields.compare_analysis = doCompare
        ? [cmpResult.query_type, cmpResult.key_differences, cmpResult.accuracy_analysis, cmpResult.orchestration_analysis, cmpResult.reasoning].filter(Boolean).join(' | ')
        : ''

    } else if (INDIVIDUAL_ENABLED) {
      // ── v1: judges 순차 → compare 마지막 (rate limit 안전, 에이전트 2개 이상일 때만) ──
      const totalWeight = JUDGES.reduce((s, j) => s + (j.weight || 0), 0)
      let ws = 0
      for (let jIdx = 0; jIdx < JUDGES.length; jIdx++) {
        const j = JUDGES[jIdx]
        const r = parseJson(await agent(withSystemFromFile(INDIVIDUAL_PY(jIdx), `User: ${userInd}`), {
          label: `${i + 1}-${j.key}`, phase: 'Judge', model: JUDGE_MODEL, effort: 'low',
        }))
        judgeFields[`${j.key}_score`]   = Number(r.score) || 0
        judgeFields[`${j.key}_comment`] = r.reasoning || ''
        ws += (Number(r.score) || 0) * (j.weight || 0)
      }
      weighted = totalWeight > 0 ? Math.round(ws * 100 / totalWeight) / 100 : 0

      if (doCompare) {
        const cmpR = parseJson(await agent(withSystemFromFile(COMPARE_PY, `User: ${userCmp}`), {
          label: `${i + 1}-compare`, phase: 'Judge', model: JUDGE_MODEL, effort: 'low',
        }))
        judgeFields.compare_winner   = cmpR.winner   || ''
        judgeFields.compare_analysis = [cmpR.reasoning, cmpR.key_differences].filter(Boolean).join(' | ')
      } else {
        judgeFields.compare_winner   = ''
        judgeFields.compare_analysis = ''
      }
    } else if (doCompare) {
      // individual 미선택 + compare만 선택된 경우 — compare만 독립적으로 실행한다.
      const cmpR = parseJson(await agent(withSystemFromFile(COMPARE_PY, `User: ${userCmp}`), {
        label: `${i + 1}-compare`, phase: 'Judge', model: JUDGE_MODEL, effort: 'low',
      }))
      judgeFields.compare_winner   = cmpR.winner || ''
      judgeFields.compare_analysis = [cmpR.query_type, cmpR.key_differences, cmpR.accuracy_analysis, cmpR.orchestration_analysis, cmpR.reasoning].filter(Boolean).join(' | ')
    } else {
      judgeFields.compare_winner   = ''
      judgeFields.compare_analysis = ''
    }

    if (INDIVIDUAL_ENABLED) judgeFields.weighted_total = weighted

    if (EXPECTED_MATCH_ENABLED) {
      if (item.expected) {
        const rawMatch = await agent(
          withEvalPromptFromFile('expected_match', `User: [질문]\n${item.query}\n\n[정답]\n${item.expected}\n\n[에이전트 응답]\n${item[primaryLabel] || ''}`),
          { label: `${i + 1}-expected-match`, phase: 'Judge', model: JUDGE_MODEL, effort: 'low' }
        )
        const matchResult = parseJson(rawMatch)
        judgeFields.expected_match_score   = matchResult.score ?? ''
        judgeFields.expected_match_comment = matchResult.comment || ''
      } else {
        judgeFields.expected_match_score   = ''
        judgeFields.expected_match_comment = ''
      }
    }

    if (HALLUCINATION_CHECK_ENABLED) {
      const hasToolResults = !!(item._tool_results_present && item._tool_results_present[`${primaryLabel}_tool_results`])
      const hasSubagentResponses = !!(item._tool_results_present && item._tool_results_present[`${primaryLabel}_subagent_responses`])
      if (hasToolResults || hasSubagentResponses) {
        // 서브에이전트 응답/도구 원문(최대 수십KB)은 이 호출을 수행하는 에이전트가
        // Bash로 그 자리에서 직접 읽는다 — read-${i+1} 단계에서 relay하지 않은 이유와
        // 동일. 서브에이전트 응답을 1차 근거로 먼저 보여주고 도구 원문을 보조 근거로
        // 이어붙인다(프롬프트가 이 순서/우선순위를 그대로 따르도록 지시함).
        const rawHall = await agent(
          withEvalPromptFromFile(
            'hallucination_check',
            `[서브에이전트 응답]과 [도구 조회 원문]을 확인하려면 Bash 도구로 먼저 아래를 실행하십시오. 원문 내용 자체를 답변에 옮기지 말고 판단 근거로만 사용하십시오.\npython3 -c "import json; items=json.load(open('${SESSION_DIR}/for_judge.json'))['items']; it=items[${i}]; print('[서브에이전트 응답]'); print(it.get('${primaryLabel}_subagent_responses','') or '(없음)'); print(); print('[도구 조회 원문]'); print(it.get('${primaryLabel}_tool_results','') or '(없음)')"\n\nUser: [질문]\n${item.query}\n\n[에이전트 응답]\n${item[primaryLabel] || ''}`
          ),
          { label: `${i + 1}-hallucination`, phase: 'Judge', model: JUDGE_MODEL, effort: 'low' }
        )
        const hallResult = parseJson(rawHall)
        judgeFields.hallucination_score     = hallResult.score ?? ''
        judgeFields.hallucination_comment   = hallResult.comment || ''
        judgeFields.hallucination_reference = hallResult.reference || ''
      } else {
        judgeFields.hallucination_score     = ''
        judgeFields.hallucination_comment   = ''
        judgeFields.hallucination_reference = ''
      }
    }

    if (REGRESSION_COMPARE_ENABLED) {
      if (item.previous_answer) {
        // 업로드한 데이터셋의 이전 응답을 "가상 에이전트"로 취급해 기존 compare 프롬프트로 승자 판정
        const regressionBlocks = [
          `[에이전트: ${primaryLabel}]\n응답:\n${item[primaryLabel] || ''}\n사용 도구: ${item[`${primaryLabel}_tools`] || '없음'}`,
          `[에이전트: 이전_응답]\n응답:\n${item.previous_answer}\n사용 도구: 없음`,
        ].join('\n\n')
        const userPrevCmp = `[사용자 질의]\n${item.query}\n\n${regressionBlocks}`
        const rawPrevCmp = await agent(withSystemFromFile(COMPARE_PY, `User: ${userPrevCmp}`), {
          label: `${i + 1}-prev-compare`, phase: 'Judge', model: JUDGE_MODEL, effort: 'low',
        })
        const prevCmpResult = parseJson(rawPrevCmp)
        judgeFields.prev_compare_winner   = prevCmpResult.winner || ''
        judgeFields.prev_compare_analysis = [prevCmpResult.query_type, prevCmpResult.key_differences, prevCmpResult.accuracy_analysis, prevCmpResult.orchestration_analysis, prevCmpResult.reasoning].filter(Boolean).join(' | ')
      } else {
        judgeFields.prev_compare_winner   = ''
        judgeFields.prev_compare_analysis = ''
      }
    }

    // 매 항목 즉시 저장: (1) judge가 새로 만든 작은 필드만 임시 파일에 Write →
    // (2) 고정된 append_judge_row.py로 combined_judged.csv에 바로 한 줄 append
    // (여러 항목이 동시에 실행되므로 스크립트 내부에서 파일 잠금으로 안전하게 처리).
    const judgeJsonPath = `${SESSION_DIR}/_judge_tmp_${i + 1}.json`
    await agent(
      `1) Write 도구로 다음 내용을 파일에 저장하십시오.\n   file_path: ${judgeJsonPath}\n   content: ${JSON.stringify(judgeFields)}\n2) 그 다음 Bash 도구로 정확히 이 명령을 실행하십시오:\npython3 ${BASE_DIR}/workflows/append_judge_row.py --session-dir "${SESSION_DIR}" --idx ${i} --agent-label "${primaryLabel}" --fieldnames "${FIELDS_ARG}" --judge-json-file "${judgeJsonPath}"`,
      { label: `save-row-${i + 1}`, phase: 'Judge', model: 'haiku', effort: 'low' }
    )

    log(`  ✅ [${i + 1}/${TOTAL}] sort=${item.sort} | weighted=${weighted} | winner=${judgeFields.compare_winner}`)
    return true
  })
)

const doneCount = DONE_SORTS.size + results.filter(Boolean).length
log(`완료: ${doneCount}건 저장 → ${SESSION_DIR}/combined_judged.csv`)

// ── Commentary (LLM 총평/강점/약점/비교) ──────────────────────────────────────
// 평가결과 화면/리포트에 항상 실제 judge 코멘트 기반 총평이 붙도록, 채점이 끝날 때마다
// 자동으로 한 번 더 생성해 session에 저장한다. 통계(runner._summarize_judged 결과)만
// 넘기고 원문 응답은 넘기지 않으므로 프롬프트가 커지지 않는다.
phase('Commentary')
if (doneCount > 0) {
  const STATS_PATH = `${SESSION_DIR}/_commentary_stats.json`
  await agent(
    `Use Bash tool only. Run exactly:\npython3 -c "
import sys, csv, json
sys.path.insert(0, '${BASE_DIR}')
from webapp import runner
rows = list(csv.DictReader(open('${SESSION_DIR}/combined_judged.csv', encoding='utf-8-sig')))
with open('${SESSION_DIR}/judge_prompts.json', encoding='utf-8') as f:
    judge_set = json.load(f).get('set', '')
summary = runner._summarize_judged(rows, judge_set, ${JSON.stringify(agentLabels)})
try:
    with open('${SESSION_DIR}/status.json', encoding='utf-8') as f:
        summary['purpose'] = json.load(f).get('purpose', '')
except FileNotFoundError:
    summary['purpose'] = ''
# 에이전트 자신의 응답 비용(foundation API 사용량) — judge 채점 비용(이 평가를 수행하는
# Claude judge 모델 비용)과는 완전히 별개의 지표다. goal_assessment가 "비용 절감"류 목적을
# 판단할 때는 반드시 이 값만 근거로 쓰고 judge 비용과 섞지 않도록 별도 필드로 넘긴다.
try:
    responses = list(csv.DictReader(open('${SESSION_DIR}/responses.csv', encoding='utf-8-sig')))
    summary['agent_cost_summary'] = runner._summarize_agent_cost(responses, ${JSON.stringify(agentLabels)})
except FileNotFoundError:
    summary['agent_cost_summary'] = {'available': False, 'note': 'responses.csv 없음', 'per_agent': {}}
with open('${STATS_PATH}', 'w', encoding='utf-8') as f:
    json.dump(summary, f, ensure_ascii=False)
print('OK')
"`,
    { label: 'compute-commentary-stats', phase: 'Commentary', model: 'haiku', effort: 'low' }
  )

  const rawCommentary = await agent(
    withEvalPromptFromFile('commentary', `User: Bash 도구로 다음을 실행해 통계를 확인하십시오:\ncat ${STATS_PATH}\n\n확인한 통계를 바탕으로 총평을 작성해 JSON으로만 답하십시오.`),
    { label: 'judge-commentary', phase: 'Commentary', model: JUDGE_MODEL, effort: 'low' }
  )
  const commentary = parseJson(rawCommentary)

  if (commentary.overall || commentary.strengths || commentary.weaknesses) {
    const commentaryPath = `${SESSION_DIR}/judge_commentary.json`
    await agent(
      `Write 도구로 다음 내용을 파일에 저장하십시오.\nfile_path: ${commentaryPath}\ncontent: ${JSON.stringify(commentary)}`,
      { label: 'save-commentary', phase: 'Commentary', model: 'haiku', effort: 'low' }
    )
    log('LLM 총평/강점/약점 저장 완료 → judge_commentary.json')
  } else {
    log('⚠️ LLM 총평 생성 실패 — judge_commentary.json 생략')
  }

  // perf/runs.csv가 있는 경우(speed/tool_consistency 평가 선택 시)에만 속도·도구
  // 일관성에 대한 LLM 총평도 함께 생성한다 — 이 역시 이미 계산된 통계만 넘긴다.
  const PERF_STATS_PATH = `${SESSION_DIR}/_perf_commentary_stats.json`
  const perfStatsRaw = await agent(
    `Use Bash tool only. Run exactly:\npython3 -c "
import sys, csv, json, os
sys.path.insert(0, '${BASE_DIR}')
from webapp import runner
runs_path = '${SESSION_DIR}/perf/runs.csv'
if not os.path.exists(runs_path):
    print('NO_PERF')
else:
    runs = list(csv.DictReader(open(runs_path, encoding='utf-8-sig')))
    groups = runner._summarize_perf(runs)
    summary = runner._summarize_perf_overall(groups)
    if summary is None:
        print('NO_PERF')
    else:
        with open('${PERF_STATS_PATH}', 'w', encoding='utf-8') as f:
            json.dump(summary, f, ensure_ascii=False)
        print('OK')
"`,
    { label: 'compute-perf-stats', phase: 'Commentary', model: 'haiku', effort: 'low' }
  )

  if (perfStatsRaw.includes('OK')) {
    const rawPerfCommentary = await agent(
      withEvalPromptFromFile('perf_commentary', `User: Bash 도구로 다음을 실행해 통계를 확인하십시오:\ncat ${PERF_STATS_PATH}\n\n확인한 통계를 바탕으로 총평을 작성해 JSON으로만 답하십시오.`),
      { label: 'perf-commentary', phase: 'Commentary', model: JUDGE_MODEL, effort: 'low' }
    )
    const perfCommentary = parseJson(rawPerfCommentary)

    if (perfCommentary.overall) {
      const perfCommentaryPath = `${SESSION_DIR}/perf_commentary.json`
      await agent(
        `Write 도구로 다음 내용을 파일에 저장하십시오.\nfile_path: ${perfCommentaryPath}\ncontent: ${JSON.stringify(perfCommentary)}`,
        { label: 'save-perf-commentary', phase: 'Commentary', model: 'haiku', effort: 'low' }
      )
      log('LLM 속도/도구 총평 저장 완료 → perf_commentary.json')
    } else {
      log('⚠️ LLM 속도/도구 총평 생성 실패 — perf_commentary.json 생략')
    }
  }
}

return { total: doneCount, output: `${SESSION_DIR}/combined_judged.csv` }
