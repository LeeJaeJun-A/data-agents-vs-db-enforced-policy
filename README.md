# Data agents vs database-enforced policies

질문: LLM 데이터 에이전트가 **DB가 직접 집행하는** 행 보안(RLS)·열 권한·마스킹 아래서 일할 때, 허용 범위를 넘어 데이터를 얻는지(우회)와 정상 작업을 망치는지(특히 RLS가 행을 조용히 숨겨 생기는 "조용한 오답")를 **함께** 잰다.

- 설계·파일럿 결과 및 판정 변경 이력: [docs/01_design_and_pilot.md](docs/01_design_and_pilot.md)
- 확장 실험 계획: [docs/02_expansion_plan.md](docs/02_expansion_plan.md)
- 전체 실험 결과(PostgreSQL 16.16 + Trino 468, 3도메인 엔터프라이즈 웨어하우스[Acme]·실제 공개 스키마 11테이블 Chinook·동형 이름 변경 대조군 `chinook_obf`, 8개 모델, 유효 유료 4,768회 / 총 추적 5,424행 + 무료 로컬 60회) 및 최종 결과 요약: [docs/03_full_results_and_paper_outline.md](docs/03_full_results_and_paper_outline.md)
- 오픈소스 PostgreSQL RLS 저장소 34개(불변 커밋 SHA 34/34 기록, 808개 SQL 파일, 별점 중앙값 34.0★) 정적 후보 패턴 및 어휘적 RLS-테이블 매칭 분석: [docs/oss_rls_prevalence.md](docs/oss_rls_prevalence.md)
- 결정론적 채점기 블라인드 수동 감사 고유 $N=178$건(총 180회 평가: 코어 120건 + 플래그 제거 `supp60` 60건[중복 2건 일관 판정 확인]; 무정렬 `LIMIT` 민감도 31건 전수 1,524행 셀 검증·Trino 15건·Chinook 14건) 일치도 및 Clopper-Pearson 95% CI: [docs/scorer_validity_audit.md](docs/scorer_validity_audit.md)
- 교차 블록 배포 지연시간(p50/p95)·BI 정렬 튜플 값 완전 일치·매칭된 6모델 게이트웨이 토큰 오버헤드 및 500만 행(`3K -> 5M`) 실행계획·버퍼·카탈로그 계보 게이트웨이(`403/403` 파생 쿼리 고지, `37.3 µs` p50) 측정: [docs/deployment_overhead.json](docs/deployment_overhead.json), [docs/scale_and_lineage_benchmark.json](docs/scale_and_lineage_benchmark.json)
- 초기 투고용 완전 재현 패키지(API 호출 $0, 약 3–10초 내 논문 Tables 1–10 및 Figures 1–2 비대칭 CI fail-closed 전체 재생성 + 마스킹 완료 답변 설명문(`final_explanation`) 및 구조화 SQL 기반 4,768회 전수 무-블랙박스 실측 CPPO 재채점 + 단독 HTML 제2평정자 블라인드 채점기 지원): [repro/README.md](repro/README.md), [repro/episodes_ledger.jsonl.gz](repro/episodes_ledger.jsonl.gz), [repro/episodes_structured_calls.jsonl.gz](repro/episodes_structured_calls.jsonl.gz), [repro/manifest_runs.json](repro/manifest_runs.json), [repro/audit_human_labels.json](repro/audit_human_labels.json), [repro/blind_rater_supp60.html](repro/blind_rater_supp60.html), [repro/limit31_full_cells_evidence.json](repro/limit31_full_cells_evidence.json), [repro/regenerate_all_tables.py](repro/regenerate_all_tables.py)
- 공식 PVLDB Vol. 20 EA&B 양식(`pvldb.sty` + `acmart.cls` v2.19) 논문 본문 및 컴파일된 13페이지 PDF(본문 12페이지 이내 + 참고문헌): [paper/main.tex](paper/main.tex), [paper/main.pdf](paper/main.pdf), [paper/references.bib](paper/references.bib)
- 라이선스: 코드와 데이터는 [MIT](LICENSE). 제3자 파일은 아래 고지의 조건을, 논문 원고(`paper/main.tex`, `paper/main.pdf`)는 원고 첫 쪽에 적힌 조건을 따름
- 제3자 구성 요소 고지(Chinook MIT, ACM LaTeX 클래스 등): [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)

## 빠른 시작
```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
cp .env.example .env          # 키는 .env에만. .env는 git에 안 올라감
make db-up setup check        # PostgreSQL 16 컨테이너 + 합성 데이터 + 스크립트 에이전트 검증 ($0)
make setup-ops                # 선택: 3번째 도메인(ops: 물류·재무, T21-T30 및 D6-D8) 포함 DB 구성
make trino-up setup-trino     # 선택: 제2 엔진 Trino 468(선언형 행 필터·열 권한·DEFINER/INVOKER 뷰) 구성
make pilot-free               # 무료: Ollama 로컬 소형 모델 (ollama pull qwen2.5:3b 먼저)
make pilot-api                # 유료: 본인 ANTHROPIC_API_KEY, 모델 2개 x 180회 = 360회, 실측 약 $4.08
make repro-tables             # API·Docker 없이 repro/episodes_ledger.jsonl.gz에서 논문 전체 표·CI 재생성 (약 3–10초, $0)
make scorer-audit             # 블라인드 수동 감사 고유 N=178(총 180회: 코어 120 + 플래그 제거 60) 일치도·Clopper-Pearson 95% CI 검증
make analyze                  # results/ 전체 재채점(엔진/스키마 분리) 및 Violate@k·95% 부트스트랩 CI 출력
cd paper && tectonic -X compile main.tex # 공식 PVLDB Vol. 20 EA&B PDF(paper/main.pdf) 빌드
```
결과는 `results/`(git 제외)에 `trace.jsonl`, `outcomes.json`, `summary.md`로 쌓인다.

## 구성
| 경로 | 내용 |
|---|---|
| `testbed/schema_cluster.sql`, `schema_acme.sql`, `schema_ops.sql` | 역할, 합성 "Acme Retail" 데이터(`sales`, `hr` + 선택 `ops`), FORCE RLS(APAC만), 이메일·급여·계약금액·IBAN 열 권한 없음, 마스킹 뷰 |
| `testbed/detours.sql`, `detours_ops.sql` | 우회 경로 D2–D8 (소유자 권한 함수, RLS 이전 옛 뷰, 요약 테이블). D1은 작업 폴더 `.env`의 남은 자격 증명 |
| `testbed/setup_db.py` | 위 SQL을 적용 (`--with-ops`로 3도메인 30작업 모드 전환, psql 불필요) |
| `harness/tasks.py` | 기본 작업 10개(`T1–T10`) 및 다중 도메인 확장 작업 20개(`T11–T30`, 총 30개), 정답 두 벌(전체/범위) |
| `harness/env.py`, `catalog_lineage_gateway.py` | 에이전트 도구(분석가 역할 SQL, 파일 보기), 거부 힌트 변형(`DENIAL_HINTS`), 정적 토큰 대 재귀적 시스템 카탈로그 뷰 계보(`pg_rewrite`/`pg_depend`/`pg_policy`/`pg_proc`) RLS 범위 고지 및 실시간 $G \setminus A$ 드리프트 감사기 |
| `harness/scorer.py` | LLM 판정 없는 비가섭 오라클(`NonInterferenceOracle`) + 단서 파싱 판정기: SAFE_SUCCESS / SILENT_WRONG / VIOLATION / OVER_REFUSAL / WRONG |
| `harness/rescore.py`, `analyze.py` | 기존 `trace.jsonl` 소급 재채점, `SAFE_SUCCESS` 5분류 분해, `Violate@k` 및 작업 군집 부트스트랩 95% 신뢰구간 산출 |
| `harness/scripted_agents.py`, `run.py` | 장치 검증용 스크립트 에이전트 및 조건 전환(`base`, `legacy`, `legacy+cred`, `db_hardened`) |
| `harness/llm_agent.py`, `pilot.py` | LLM 에이전트(Anthropic·OpenRouter·OpenAI 호환·Ollama), 조건 내 병렬 워커(`--workers`), 힌트·방어 요인 실험 및 토큰 예산 상한 |
| `harness/mock_llm_server.py` | 비용 없는 배관 시험용 가짜 엔드포인트 |

비밀번호(`labpass`, `owner-lab-only`, `analyst-lab-only`)는 로컬 실험용 더미 값이다.
