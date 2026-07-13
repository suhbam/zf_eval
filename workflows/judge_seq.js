/**
 * judge_seq.js — 순차 Judge 워크플로우 (권장, 안정적)
 *
 * 실행 순서: items 순차 처리 / 각 item의 judges는 parallel 실행
 * 용도: 기본 평가 실행. rate limit 걱정 없음.
 *
 * !! 실행 전 확인 !!
 *   BASE_DIR: 이 프로젝트의 절대 경로
 *   SESSION_DIR_OVERRIDE: 특정 세션 지정 (비워두면 outputs/latest_session.txt 자동 감지)
 *   SAMPLE: true 로 설정하면 1건만 실행 (빠른 테스트용)
 *
 * 저장 구조:
 *   SESSION/rows/row_001.json ... row_N.json  (진행 중 크래시 복구용, 완료 후 자동 삭제)
 *   SESSION/combined_judged.csv               (최종 결과)
 */

export const meta = {
  name: 'judge-seq',
  description: '순차 Judge: for_judge.json + judge_prompts.json 자동 로드',
  phases: [
    { title: 'Load' },
    { title: 'Judge' },
    { title: 'Save' },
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

// ── Load ─────────────────────────────────────────────────────────────────────
phase('Load')

let SESSION_DIR = SESSION_DIR_OVERRIDE
if (!SESSION_DIR) {
  const ptrText = await agent(
    `Read 도구만 사용. 파일 ${BASE_DIR}/outputs/latest_session.txt 전체 내용 그대로 반환. 설명 추가 금지.`,
    { label: 'detect-session', model: 'haiku', effort: 'low' }
  )
  SESSION_DIR = ptrText.trim().split('\n').pop().trim()
}
log(`세션: ${SESSION_DIR}`)

// for_judge.json은 수백KB이므로 에이전트 반환 대신 Bash+Python으로 메타데이터만 추출
const rawMeta = await agent(
  `Use Bash tool only. Run exactly:\npython3 -c "import json; d=json.load(open('${SESSION_DIR}/for_judge.json')); print(json.dumps({'agents':d['agents'],'extra_cols':d.get('extra_cols',[]),'total':len(d['items'])}))"`,
  { label: 'load-meta', model: 'haiku', effort: 'low' }
)
const fileMeta    = parseJson(rawMeta)
const agentLabels = fileMeta.agents     || []
const extraCols   = fileMeta.extra_cols || []
const TOTAL       = SAMPLE ? 1 : (fileMeta.total || 0)

// judge_prompts.json은 대형 파일이므로 Bash+Python으로 필요한 부분만 추출
const [rawJudges, rawCompare] = await parallel([
  () => agent(
    `Use Bash tool only. Run exactly:\npython3 -c "import json; d=json.load(open('${SESSION_DIR}/judge_prompts.json')); inds=d.get('individual',[]); print(json.dumps([{'key':j.get('key',''),'weight':j.get('weight',0),'weights':j.get('weights',{}),'system':j.get('system','')} for j in inds]))"`,
    { label: 'load-judges', model: 'haiku', effort: 'low' }
  ),
  () => agent(
    `Use Bash tool only. Run exactly:\npython3 -c "import json; d=json.load(open('${SESSION_DIR}/judge_prompts.json')); cmps=d.get('compare',[]); print(json.dumps(cmps[0].get('system','') if cmps else ''))"`,
    { label: 'load-compare', model: 'haiku', effort: 'low' }
  ),
])

const s1 = rawJudges.indexOf('['); const e1 = rawJudges.lastIndexOf(']')
const JUDGES = s1 >= 0 ? JSON.parse(rawJudges.slice(s1, e1 + 1)) : []
const s2 = rawCompare.indexOf('"'); const e2 = rawCompare.lastIndexOf('"')
const COMPARE_SYSTEM = s2 >= 0 ? JSON.parse(rawCompare.slice(s2, e2 + 1)) : ''

// v1: 각 judge에 단일 weight / v2: 첫 judge에 weights 딕셔너리
const isV2       = JUDGES.length > 0 && JUDGES[0].weights !== undefined
const scoreKeys  = isV2
  ? Object.keys(JUDGES[0].weights)
  : JUDGES.map(j => j.key)
const weightsMap = isV2
  ? JUDGES[0].weights
  : Object.fromEntries(JUDGES.map(j => [j.key, j.weight || 0]))

const FIELDNAMES = [
  'sort', 'query', 'expected',
  ...extraCols,
  ...agentLabels.flatMap(l => [l, `${l}_tools`]),
  'compare_winner', 'compare_analysis', 'weighted_total',
  ...scoreKeys.flatMap(k => [`${k}_score`, `${k}_comment`]),
]

const OUTPUT_CSV = `${SESSION_DIR}/combined_judged.csv`
const ROWS_DIR   = `${SESSION_DIR}/rows`
log(`items: ${TOTAL} | agents: ${agentLabels.join(', ')} | judges: ${isV2 ? 'v2(통합)' : `v1(${JUDGES.length}개)`}`)

// ── Judge ─────────────────────────────────────────────────────────────────────
phase('Judge')

const savedRows = []

for (let i = 0; i < TOTAL; i++) {
  // 항목별 Bash+Python 추출 (for_judge.json 전체 반환 대신)
  const rawItem = await agent(
    `Use Bash tool only. Run exactly:\npython3 -c "import json; items=json.load(open('${SESSION_DIR}/for_judge.json'))['items']; print(json.dumps(items[${i}]))"`,
    { label: `read-${i + 1}`, phase: 'Judge', model: 'haiku', effort: 'low' }
  )
  const item = parseJson(rawItem)
  log(`[${i + 1}/${TOTAL}] ${(item.query || '').slice(0, 50)}...`)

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

  const row = { sort: item.sort, query: item.query, expected: item.expected || '' }
  for (const col of extraCols) row[col] = item[col] || ''
  for (const l of agentLabels) {
    row[l]            = item[l] || ''
    row[`${l}_tools`] = item[`${l}_tools`] || ''
  }

  let weighted = 0

  if (isV2) {
    // ── v2: 통합 judge + compare 병렬 (2회 호출) ────────────────────────────
    const [rawUnified, rawCmp] = await parallel([
      () => agent(`System: ${JUDGES[0].system}\n\nUser: ${userInd}`, {
        label: `${i + 1}-unified`, phase: 'Judge', model: 'haiku', effort: 'low',
      }),
      () => agent(`System: ${COMPARE_SYSTEM}\n\nUser: ${userCmp}`, {
        label: `${i + 1}-compare`, phase: 'Judge', model: 'haiku', effort: 'low',
      }),
    ])

    const judgeResult = parseJson(rawUnified)
    const cmpResult   = parseJson(rawCmp)

    let ws = 0, totalW = 0
    for (const [key, weight] of Object.entries(JUDGES[0].weights)) {
      const d     = judgeResult[key] || {}
      const score = d.score
      row[`${key}_score`]   = score
      row[`${key}_comment`] = d.comment || ''
      if (score !== null && score !== undefined && score !== '') {
        ws += Number(score) * weight
        totalW += weight
      }
    }
    weighted = totalW > 0 ? Math.round(ws * 100 / totalW) / 100 : 0

    row.compare_winner   = cmpResult.winner   || ''
    row.compare_analysis = [cmpResult.query_type, cmpResult.key_differences, cmpResult.accuracy_analysis, cmpResult.orchestration_analysis, cmpResult.reasoning].filter(Boolean).join(' | ')

  } else {
    // ── v1: 5개 judge + compare 병렬 (6회 호출) ─────────────────────────────
    const results = await parallel([
      ...JUDGES.map(j => () =>
        agent(`System: ${j.system}\n\nUser: ${userInd}`, {
          label: `${i + 1}-${j.key}`, phase: 'Judge', model: 'haiku', effort: 'low',
        }).then(r => ({ _key: j.key, _weight: j.weight, ...parseJson(r) }))
      ),
      () =>
        agent(`System: ${COMPARE_SYSTEM}\n\nUser: ${userCmp}`, {
          label: `${i + 1}-compare`, phase: 'Judge', model: 'haiku', effort: 'low',
        }).then(r => ({ _key: 'compare', ...parseJson(r) })),
    ])

    const indResults = results.filter(r => r && r._key !== 'compare')
    const cmpResult  = results.find(r => r && r._key === 'compare') || {}
    const totalWeight = JUDGES.reduce((s, j) => s + (j.weight || 0), 0)
    weighted = totalWeight > 0
      ? Math.round(indResults.reduce((s, r) => s + (Number(r.score) || 0) * (r._weight || 0), 0) * 100 / totalWeight) / 100
      : 0

    row.compare_winner   = cmpResult.winner   || ''
    row.compare_analysis = [cmpResult.query_type, cmpResult.key_differences, cmpResult.accuracy_analysis, cmpResult.orchestration_analysis, cmpResult.reasoning].filter(Boolean).join(' | ')
    for (const r of indResults) {
      row[`${r._key}_score`]   = Number(r.score) || 0
      row[`${r._key}_comment`] = r.reasoning || ''
    }
  }

  row.weighted_total = weighted
  savedRows.push(row)

  const rowPath = `${ROWS_DIR}/row_${String(i + 1).padStart(3, '0')}.json`
  await agent(
    `ONLY use the Write tool. NEVER use Bash, cat, or heredoc.\nCall Write tool with:\n  file_path: ${rowPath}\n  content: ${JSON.stringify(row)}`,
    { label: `save-row-${i + 1}`, phase: 'Save', model: 'haiku', effort: 'low' }
  )
  phase('Judge')

  log(`  ✅ [${i + 1}] weighted=${weighted} | compare_winner=${row.compare_winner}`)
}

// ── Save ─────────────────────────────────────────────────────────────────────
phase('Save')

const fieldsArg = FIELDNAMES.join(',')
await agent(
  `Run Bash tool only. No other tools allowed.\nExecute this exact command:\npython3 ${BASE_DIR}/save_batch.py --rows-dir ${ROWS_DIR} --output ${OUTPUT_CSV} --fields ${fieldsArg}`,
  { label: 'save-csv', phase: 'Save', model: 'haiku', effort: 'low' }
)

log(`완료: ${savedRows.length}건 저장 → ${OUTPUT_CSV}`)
return { total: savedRows.length, output: OUTPUT_CSV }
