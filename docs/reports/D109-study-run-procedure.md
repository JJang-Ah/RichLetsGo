# D109 지수 눌림목 · 1단계 실행 사전 등록

M2-12 §5c. [등록 JSON](D109-study-preregistration.json)은 #98 도구와 #97 동결 데이터가 모두 포함된 커밋을 지정한다. 이 PR은 등록만 한다. Claude 검토·병합 후 §5d에서 같은 입력으로 오프라인 판정을 한 번 실행한다.

| 항목 | 고정값 |
|---|---|
| 코드 C (#97 병합) | `346988c1abc9cffc0d78ca22733672b85b0b5185` |
| 동결 manifest SHA-256 | `0ba82baefb9a25e0fcccecba4e16afcf41559ebdbc8ddb59a7ceec584403c86e` |
| C의 M2-12 명세 SHA-256 | `0e53ba34e59f1e371ba747caed4e00702dfef886114e529de5f6217820de0c38` |
| 등록 JSON SHA-256 | `e1d796681734610bb1e4086a34e4539c3090fe8147e2f354b84d80762e5ab9d3` |

[동결 manifest](D109-etf-manifest.json)의 SPY·QQQ CSV와 계약 규격을 사용한다. 달력은 exchange_calendars 4.13.2의 XNYS 5,744세션이다. 판정은 2009-01-02~2026-10-30(양 끝 포함), 워밍업은 2004-01-02~2008-12-31이다. 이후 운영 문서(#99 포함)가 바뀌어도 판정 도구는 C에 있는 명세의 바이트를 검사한다.

## 병합 뒤 한 번만 실행

등록 PR이 병합된 **메인 checkout 루트**에서 다음 PowerShell을 실행한다. 등록 JSON은 병합본에서, 도구·명세·manifest·CSV는 별도의 깨끗한 C checkout에서 읽는다. 같은 PC에서 메인 checkout의 부모 폴더를 기준으로 아래 캠페인 이름을 한 번만 사용한다. 기존 캠페인이 있으면 표식과 결과를 보존하고 중단한다.

```powershell
$ErrorActionPreference = 'Stop'
$registration = (Resolve-Path 'docs/reports/D109-study-preregistration.json').Path
if ((Get-FileHash $registration).Hash -ne 'e1d796681734610bb1e4086a34e4539c3090fe8147e2f354b84d80762e5ab9d3') { throw 'registration mismatch' }
$pin = Get-Content -Raw -Encoding utf8 $registration | ConvertFrom-Json
$parent = Split-Path -Parent (Get-Location).Path
$checkout = Join-Path $parent 'd109-stage1-code'
$campaign = Join-Path $parent 'd109-stage1-run'
if (Test-Path -LiteralPath $campaign) { throw 'campaign already exists' }
if (-not (Test-Path -LiteralPath $checkout)) {
    git worktree add --detach $checkout $pin.code
    if ($LASTEXITCODE) { throw 'checkout failed' }
}
Set-Location -LiteralPath $checkout
if ((git rev-parse HEAD) -ne $pin.code -or (git status --porcelain)) { throw 'clean C required' }
$manifest = (Resolve-Path 'docs/reports/D109-etf-manifest.json').Path
if ((Get-FileHash $manifest).Hash -ne $pin.manifest_sha256) { throw 'manifest mismatch' }
if ((Get-FileHash 'docs/tasks/M2-12-d109-index-dip.md').Hash -ne $pin.spec_sha256) { throw 'spec mismatch' }
py -3.14 -m venv .venv
if ($LASTEXITCODE) { throw 'venv failed' }
$python = (Resolve-Path '.venv/Scripts/python.exe').Path
& $python -m pip install -e . 'exchange_calendars==4.13.2'
if ($LASTEXITCODE) { throw 'install failed' }
& $python tools/d109_study.py --registration $registration --manifest $manifest --campaign $campaign
if ($LASTEXITCODE) { throw 'study failed; preserve campaign and report' }
```

도구는 등록·입력 검증 뒤 캠페인 폴더를 배타 생성하고 `run-started`에 등록 JSON의 해시를 기록한다. 예외가 발생하면 원인·종료 상태·표식 유무를 보고하고 재실행하지 않는다. 성공하면 `result.json`을 바이트 그대로 보존하고 SHA-256, manifest 해시, 등록 해시와 함께 별도 결과 PR에 게시한다.

## 판정과 기술용 출력

단일 공유 계좌의 비용 포함 장부(`judgment`)에서 M2-12 §4의 일곱 조건을 모두 충족해야 GO다. 거래 ≥100, 월수익 평균 >0이고 t ≥2, 비용 후 CAGR ≥15%, 종가 MDD ≤20%, 상위 5% 거래 제거 후 순손익 >0, 세 소구간 각각 순손익 >0, 두 종목 각각 순손익 >0을 반올림 전에 판정한다. 자본 소진은 NO_GO다. 결과 PR에는 각 조건의 값과 통과 여부, 비용·제외·청산 사유, 독립적인 비용 0 장부를 함께 싣는다.

노출 비율은 시가 처리 뒤 보유한 세션 수를 처리 세션 수로 나눈다. 장중 손절일도 포함한다. 연도별 손익은 진입 체결 연도에 귀속한다. 기술용 평균 보유일은 장중 손절 전에 그 세션을 1일 가산한 값이다(#98 P3).
