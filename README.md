# kr-governance-tracker

공정거래위원회 연간 공시대상기업집단 소유지분도(노트북 소스 추출본) × OpenDART 수시공시 × 가치·배당·성장(30점) 정량평가 일 3회 자동 모니터링 저장소입니다.

## 주요 파일
- `config/rules.json`: 30점 배점 기준, 1~5군 동적 승격 키워드, 무효화 게이트 설정
- `data/annual/conglomerates_2026.json`: 연간 소유지분도 상장사 중심 원장 (샘플 시드 포함)
- `scripts/scoring_engine.py`: 가치(10) + 배당(10) + 성장(10) = 30점 평가 및 동적 승격 로직
- `scripts/dart_collector.py`: OpenDART 기업코드·공시 및 네이버 금융 실시간 지표 수집기
- `scripts/annual_diff_loader.py`: 직전 연도 vs 신규 연도 소유지분도 자동 Diff 생성기
- `scripts/run_routine.py`: 일 3회(`pre` / `mid` / `close`) 통합 실행 및 리포트·메일 발송기
- `.github/workflows/governance_3x.yml`: GitHub Actions 자동 스케줄 및 테스트 워크플로우

## 빠른 테스트
```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
python scripts/run_routine.py --mode close --dry-run
```
