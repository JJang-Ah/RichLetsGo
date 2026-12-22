# M3-06 서비스 설치·운영 확인

이 문서의 명령은 운영자가 직접 실행한다. 구현 검증에서는 실행하지 않았다. PowerShell 7.3 이상, 운영 가상환경의 Python, 사용자가 설치한 NSSM 2.24 이상을 사용한다. NSSM 실행 파일은 저장소에 포함하지 않는다.

## 사전 준비

1. 같은 사용자 계정의 Windows 자격 증명 관리자에 기존 Trader control token과 Telegram bot 항목을 준비한다. Watchdog은 Bybit 키를 읽지 않는다. 토큰 값을 인자/파일에 넣지 않는다.
2. 기존 설정에 `config.example.toml`의 `[watchdog]` 항목을 명시한다. 경로는 설정 파일 부모 기준이다. `state_dir`는 해당 환경 전용 로컬 폴더로 둔다. 예시는 10초 점검, 120초 지속 후 알림, 900초 반복, 봉 3900초, 여유 5GiB, 600초 안 최대 5회 시작, 재시작 간격 30초다. 운용자가 확정할 운영 값이며 위험 한도는 아니다.
3. Watchdog은 `control.port`(AppConfig의 trader_port)의 `127.0.0.1 /watchdog`만 GET한다. 리디렉션·환경 프록시를 사용하지 않는다. DB는 mode=ro/query_only로 meta.environment 한 행만 확인한다. DB 장애가 Bot 경로를 막지 않는다. 주기적 감시 알림은 메모리 상태이며 Watchdog 재시작 후 지속 시간부터 다시 센다. Telegram 전달 exactly-once는 보장하지 않는다.
4. 프로젝트 루트에서 서비스에 사용할 Python으로 설치한다. Trader·Watchdog만 사용하면 `& $VenvPython -m pip install .`을 실행하고 등록 명령에서 `-DashboardPath $DashboardDeployPath`를 뺀다. Dashboard까지 등록하면 먼저 `& $VenvPython -m pip install ".[dashboard]"`를 실행하고 `& $VenvPython -c "import jinja2, python_multipart, richletsgo_dashboard.app"`가 성공하는지 확인한다. 기본 설치에 화면 경로를 주면 시작 실패가 반복돼 재시작 한도에 걸릴 수 있다. 서비스 계정에 코드 읽기, 설정 읽기, log/state/DB/backup 폴더 권한을 준다. 시크릿 값을 로그에 붙여넣지 않는다. 저장소에 Dashboard 코드가 있어도 배포 경로를 명시하지 않으면 해당 서비스만 생략한다.

## 경량 설치 점검 (일반 PowerShell)

서비스에 지정할 Windows 사용자로 먼저 확인한다. 운영 환경과 계좌 식별자는 등록할 값과 맞춘다. 실제 키나 비밀번호를 인자로 주지 않는다.

```powershell
& $VenvPython -I -m richletsgo_watchdog.inspection $ConfigPath demo $AccountId --check
```

환경 다음에 DB 파일, 시작 기록 폴더, 로그, 백업, 보호 저널 경로가 차례로 나온다. 상대 경로 기준은 설정 파일의 부모다. 설정 검사 실패 시 예시 설정의 항목 이름·형식과 대조한다. 역할별 OK는 현재 Windows 사용자가 필요한 자격 증명을 읽을 수 있다는 뜻이다. 누락·읽기 실패 항목은 이름만 표시한다. 화면을 설치하지 않으면 Dashboard 전용 접근 코드는 생략해도 된다. 서버 연결과 주문 가능성은 여기서 시험하지 않는다.

## 누적 DB의 V003 적용 전 확인

**editable 설치는 운영 checkout에서 `git pull`을 하기 전에 V002 백업과 별도 사본 검증을 끝낸다.** 이 안내는 먼저 GitHub 또는 별도 checkout에서 읽는다. 브랜치 전환도 실행 코드를 바꾼다. 이미 갱신했다면 V003으로 V002 백업을 시도하지 말고 보존한 V002 패키지와 그 환경을 사용한다. 신규 빈 DB는 현재 버전의 migrate로 준비한다.

### 1. 자동 실행 차단과 기록 (관리자)

1. 점검 시간을 확보하고 계좌·환경·기존 DB 파일 위치와 여유 공간을 확인한다. 기존 패키지 버전과 커밋, 설정, 보호 저널을 보존한다. 아래 운영 종료 절차대로 주문·보유·손절과 대체 감시를 먼저 확인한다.
2. 재부팅 후에도 남는 점검 기록에 서비스 관리 창의 `RichLetsGo-Trader`, `RichLetsGo-Watchdog`, 설치된 경우 `RichLetsGo-Dashboard`의 **각각의 시작 유형과 현재 상태**를 적는다. 자동(지연된 시작)도 구분한다. 작업 스케줄러의 `RichLetsGo-SQLiteBackup` 사용 여부, 실행 시각과 상태도 기록한다. 없는 항목은 미설치로 표시한다.
3. 예약 백업이 활성화돼 있으면 **사용 안 함**으로 바꾸고, 이미 실행 중이면 정상 완료와 결과를 확인한다. 실행 중인 백업을 강제 종료하지 않는다. 자동 또는 지연 자동 서비스는 **수동**으로 바꾼다. 기존 수동·사용 안 함은 그대로 둔다. 서비스 시작 유형만 바꿔도 현재 프로세스는 남는다. 화면, Trader, Watchdog 순으로 정상 중지하고 설치된 대상 모두 중지됨, 예약 백업 비활성 및 실행·대기 중 작업 없음, 다른 DB 쓰기 없음까지 확인한다.
4. 점검 도중 재부팅하면 자동 실행 차단 상태와 마지막 완료 단계를 다시 확인한다. 실패·중단 시 차단을 유지한다. 새 코드가 V002 DB로 부팅을 반복하면 재시작 한도에 걸릴 수 있다.

### 2. 구버전 백업 분리 (서비스 계정)

백업 파일명은 UTC 날짜 기준 `demo-YYYY-MM-DD.sqlite`다. 같은 UTC 날짜의 V003 확인 백업이나 다음 날 03:15 KST 예약 백업이 같은 이름에 쓸 수 있다. 예를 들어 09:00 KST 이후 받은 백업은 다음 날 03:15 KST와 UTC 날짜가 같다. 기존 일일 백업도 보존할 필요가 있으면 이 명령을 실행하기 전에 따로 복사한다.

구버전의 `$VenvPython`, `$ConfigPath`, `$AccountId`를 사용한다. `$VaultRoot`에는 저장소·운영 데이터·예약 백업 폴더 밖에 준비한 접근 제한 보관 폴더의 절대 경로를 지정한다. 새 PowerShell에서 실행한다면 변수를 다시 지정한다. **어느 단계든 실패하면 다음 단계로 넘어가지 않는다.**

```powershell
$ErrorActionPreference = 'Stop'
$vault = (Resolve-Path -LiteralPath $VaultRoot).Path
$source = & $VenvPython -I -m richletsgo.storage backup --config $ConfigPath --account $AccountId
if ($LASTEXITCODE -ne 0 -or @($source).Count -ne 1) { throw 'V002 backup failed' }
$source = (Resolve-Path -LiteralPath $source).Path
$proof = [IO.Path]::ChangeExtension($source, 'integrity.txt')
if ((Get-Content -LiteralPath $proof -Raw).Trim() -cne 'ok') { throw 'integrity check failed' }
$folder = Join-Path $vault ('pre-V003-' + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $folder
$copy = Join-Path $folder ([IO.Path]::GetFileName($source))
$expected = (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash
[IO.File]::Copy($source, $copy, $false)
[IO.File]::Copy($proof, [IO.Path]::ChangeExtension($copy, 'integrity.txt'), $false)
if ((Get-FileHash -LiteralPath $copy -Algorithm SHA256).Hash -cne $expected -or
    (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash -cne $expected) {
    throw 'V002 backup hash mismatch'
}
$expected | Set-Content -LiteralPath "$copy.sha256" -Encoding ascii
Write-Output $copy, $expected
```

출력한 별도 보관 파일 경로와 SHA-256을 점검 기록에 남긴다. 복원 기준은 이 사본이다.

### 3. 적용과 검증 (서비스 계정)

이제 검토·병합된 패키지로 갱신한다. editable이면 이 시점에 운영 checkout을 갱신한다. 대상 환경과 기존 DB 경로를 재확인한다. V003은 커밋 시각 인덱스를 만들며 큰 DB에서는 추가 공간과 쓰기 잠금 시간이 필요하다. 다음 명령에서 `$copy`와 `$expected`는 2단계의 보관 경로와 해시다.

```powershell
$ErrorActionPreference = 'Stop'
if ((Get-FileHash -LiteralPath $copy -Algorithm SHA256).Hash -cne $expected) { throw 'check V002 copy' }
& $VenvPython -I -m richletsgo.storage migrate --config $ConfigPath --account $AccountId
if ($LASTEXITCODE -ne 0) { throw 'V003 migration failed' }
$current = & $VenvPython -I -m richletsgo.storage backup --config $ConfigPath --account $AccountId
if ($LASTEXITCODE -ne 0 -or @($current).Count -ne 1) { throw 'V003 backup failed' }
$proof = [IO.Path]::ChangeExtension($current, 'integrity.txt')
if ((Get-Content -LiteralPath $proof -Raw).Trim() -cne 'ok') { throw 'V003 integrity check failed' }
if ((Get-FileHash -LiteralPath $copy -Algorithm SHA256).Hash -cne $expected) { throw 'V002 copy changed' }
```

### 4. 복원과 자동 실행 원복

- 실패 시 서비스와 예약 작업을 그대로 멈춰 둔다. 신규 거래나 운영 쓰기 전이라면 모든 연결을 닫고 현 DB와 WAL·SHM을 한 세트로 보존한다. 별도 사본을 기록한 해시와 대조한 뒤 이전 패키지와 함께 깨끗한 위치에 복원하고 경로·환경·계좌·무결성을 확인한다. 신규 거래가 발생했으면 과거 백업을 덮어쓰지 말고 저널과 거래소 대조부터 진행한다. 버전 번호만 수동으로 바꾸지 않는다.
- 새 버전 검증 또는 이전 버전 복원 검증이 끝난 뒤 관리자가 점검 기록과 대조한다. 이번에 바꾼 서비스의 시작 유형만 원래 값으로 되돌리고, 원래 활성화된 예약 백업만 다시 사용으로 바꾼다. 놓친 예약 작업이 바로 실행될 수 있어 완료 상태와 다음 예약 시각을 확인한다. 누군가 별도로 바꾼 항목은 덮어쓰지 않는다.
- 원래 중지된 서비스는 켜지 않는다. 재기동할 때는 별도 운영 승인과 점검 절차에 따라 Watchdog → Trader → 필요한 화면 순으로 확인한다. 시작 유형 원복은 다음 재부팅 때 자동 실행을 허용하므로 재기동 보류 중에는 자동 시작도 복원하지 말고 보류 사유를 기록한다.

## 등록 (관리자 PowerShell)

아래 변수는 운영자가 자신의 절대 경로·계정으로 채운다. 비밀번호는 NSSM의 Log on UI에만 입력한다.

```powershell
& ./ops/windows/register.ps1 -Nssm $NssmPath -Python $VenvPython -Config $ConfigPath -Account $AccountId -ServiceUser $WindowsUser -LogDirectory $LogPath -DashboardPath $DashboardDeployPath
```

화면 경로가 있으면 서비스 변경 전에 지정한 Python에서 화면 의존성과 앱을 확인한다. 누락 시 등록을 중단한다. 경로를 생략하거나 찾지 못하면 화면만 건너뛴다.

스크립트는 서비스를 disabled로 구성한 후 NSSM 편집 화면을 연다. Log on 탭에 자격 증명을 소유한 사용자를 지정하고 저장한다. StartName이 요청한 계정과 일치할 때만 Trader·Watchdog은 자동, Dashboard는 수동 시작으로 설정한다. 새 설치에도 화면 자동 시작을 원하면 등록 시 `-DashboardAutoStart`를 추가한다. 스크립트는 서비스를 시작하지 않는다. 기존 설치는 재등록하지 않는다. 기존 서비스가 있으면 덮어쓰지 않는다. 세 서비스 사이 SCM 의존성은 없으며 Trader 내부 부팅·동기화 게이트가 진입을 제어한다.

**기존 두 서비스에 화면을 추가할 때** 현재 등록 스크립트는 Dashboard만 추가하는 모드를 제공하지 않는다. 이미 설치한 Trader·Watchdog을 그대로 둔 채 `-DashboardPath`를 붙여 다시 실행하면 변경 전에 중단된다. 화면을 추가하려고 운영 중인 서비스를 지우지 않는다. 화면 서비스가 꼭 필요하면 별도 점검 시간을 정해 기존 계정·시작 유형·권한과 백업 작업을 기록하고, 아래 정상 종료·해제 절차 후 화면을 포함해 전체 등록하고 기존 운영 설정을 대조한다. 등록 기준이 바뀌므로 바로가기도 다시 만든다.

## 상태 바로가기 (서비스 계정의 일반 PowerShell)

운영 패키지를 갱신하고 이 폴더를 유지한다. 등록 후 본인만 변경할 수 있는 폴더에 새 바로가기를 만든다. 기존 설정을 바꾸거나 기존 바로가기를 덮어쓰지 않는다.

스토어판 PowerShell은 업데이트 후에도 경로가 유지되는 `%LOCALAPPDATA%\Microsoft\WindowsApps\pwsh.exe`를 사용한다. 없으면 설치가 중단되므로 Windows 설정의 앱 실행 별칭에서 pwsh.exe를 켠다. 서비스 인자 대조는 설정 경로의 대소문자만 무시한다. 승격 전에는 가상환경과 `pyvenv.cfg`의 home이 가리키는 기본 Python 폴더·실행 파일도 확인한다. 사용자 소유 경로로 거부되면 관리자가 서비스 관리 창에서 대상과 실행 계정을 확인한다.

공개 시세와 계좌 연결은 따로 표시한다. 신규 진입은 실제 진입 게이트와 DB 저장 결과 확인 여부, 정지 범위를 함께 본다. 정기 대조가 성공해도 공개 시세가 끊기면 차단된다. 구버전 응답에 `public_ws`나 `entry_open`이 없으면 미확인으로 표시한다.

```powershell
$Link = Join-Path ([Environment]::GetFolderPath('DesktopDirectory')) 'RichLetsGo-demo.lnk'
& ./ops/windows/shortcut.ps1 -Link $Link -Python $VenvPython -Config $ConfigPath -Nssm $NssmPath -Environment demo -Account $AccountId
```

- 바로가기를 열면 해당 시점의 서비스 상태를 표시한다. Watchdog 실행 표시는 Windows 서비스 상태다. 알림 전달 성공은 따로 확인한다. Trader가 실행 중이면 인증된 로컬 상태 조회로 동기화·거래소 연결·진입 게이트와 정지를 구분한다. 일부 제한은 종목이나 전략 단위 정지를 뜻한다. 개별 주문은 여전히 위험 검사를 거친다. 미확인이면 시작·재개로 해결하려 하지 말고 등록 내용과 로그를 확인한다. Enter로 갱신하고 Q로 닫는다.
- 시작할 때만 환경과 서비스 이름을 확인하고 Y를 입력한다. Watchdog부터 시작한다. 현재 Trader는 demo로 한정한다. 시작이 거절되면 사용 안 함, 재시작 차단, 자격 증명, 등록 변경을 확인한다. 대기 중이거나 실행 중인 서비스는 다시 시작하지 않는다. 화면은 별도 시작 후 열고 인증한다. 브라우저를 닫아도 서버는 남는다. 화면 중지는 Dashboard만 대상으로 하며 권한이 없으면 관리자가 서비스 관리 창에서 해당 서비스만 정상 중지한다.
- 조회나 설치에 관리자 PowerShell을 사용하지 않는다. 서비스 ACL을 넓히지 않는다. 시작 권한 거부(5)에 한해 Windows 시스템 sc.exe의 고정 서비스 시작만 UAC로 요청한다. 결제·계좌 설정, 스크립트나 Python을 승격하지 않는다. 운영 코드는 관리자 관리 경로에 설치하고 운영 폴더와 설정은 읽기 전용, 데이터·로그 등 쓰기 폴더는 분리한다. 도구·실행 파일·설정 및 관련 경로의 소유자나 권한을 신뢰할 수 없거나 UAC를 취소하면 중단한다. 사용자 소유 개발 폴더에서는 승격이 거절될 수 있다.
- 신규 진입 정지는 텔레그램 `/pause`로 요청하고 상태를 재확인한다. Trader·Watchdog 서비스 종료는 감시와 보호 작업을 끊을 수 있다. 먼저 거래소의 미결 주문·포지션·손절과 대체 감시 수단을 직접 확인하고 운영자가 Windows 서비스 관리에서 정상 종료한다. 종료가 자동 청산이나 정지 해제를 뜻하지 않는다.

**되돌리기**  같은 일반 계정으로 `& ./ops/windows/shortcut.ps1 -Link $Link -Remove`를 실행한다. 바로가기 생성 전 기존 파일 부재, 시작 유형·서비스 계정·보안 설명자와 설정 해시를 확인하고 옆의 `.lnk.json`에 등록 기준과 생성 파일 해시를 보관한다. 변경된 링크는 보존한다. 등록 변경은 경고하고 기존 서비스·권한은 복원할 변경 자체가 없어 그대로 남긴다. 설정 변경 후에는 기존 바로가기를 제거하고 다시 만든다. 이전 패키지로 돌아가려면 안전한 종료 후 기존 가상환경과 운영 스크립트를 복원한다. DB·보호 저널·상태 기록·설정은 지우지 않는다.

서비스는 `python -m richletsgo_watchdog.service <역할> --config <절대 경로> --account <계좌>`를 실행한다. 이 래퍼는 시작 기록을 남기고 **같은 프로세스에서** 원래 모듈을 실행한다. 자식 프로세스를 띄우거나 프로세스를 종료하는 코드가 없다. NSSM 2.24에는 `AppKillProcessTree` 설정이 없으므로 기본 동작을 쓴다. 강제 종료 때 NSSM은 **그 서비스가 띄운 프로세스와 그 자식만** 끝내고, 다른 python·cmd 프로세스(D103 등)는 건드리지 않는다. 가상환경 `python.exe`는 실제 인터프리터를 자식으로 띄우는 런처이므로, 런처 PID만 끝내면 실제 Trader가 남아 재시작 때 두 개가 뜰 수 있다. 그래서 트리 종료 끄기를 쓰지 않는다(2026-11-17 Claude, NSSM 2.24 실제 등록 중 확인). 정상 종료 0과 재시작 한도 종료 78은 Exit, 다른 종료 코드는 설정 간격 후 Restart다. 공식 근거: [NSSM 사용법](https://nssm.cc/usage).

시작 횟수에는 최초 시작·운영자 재시작도 포함된다. 창 안 한도에 닿은 뒤 다음 시작은 실제 모듈을 실행하지 않고 blocked를 기록하며 78로 종료한다. 파일 오류/손상도 시작을 거절한다. 제한은 시간이 지나도 자동 해제하지 않는다. 종료 전에 DB와 무관한 Telegram sendMessage를 제한된 시간으로 시도하며 실패는 고정 문구로 stdout에 남긴다. 별도 Watchdog도 Trader/Dashboard 제한 기록을 감시한다. Watchdog 자체가 멈추거나 네트워크/봇도 실패하면 Telegram 전달을 보장할 수 없으므로 SCM 상태와 서비스 로그를 함께 확인한다.

한도 해제: 서비스가 Stopped인지 확인 → 실패 원인 조사 → 해당 역할의 `<state_dir>/<역할>.json`을 운영 기록과 함께 별도 보관 → 그 파일만 제거 → 해당 서비스 시작. 실행 중 파일을 지우거나 모든 역할 기록을 일괄 제거하지 않는다. 시작 래퍼를 SCM 밖에서 중복 실행하지 않는다.

매일 03:15 로컬 시각의 `RichLetsGo-SQLiteBackup` 작업은 동일 사용자 S4U로 기존 `richletsgo.storage backup`을 실행한다. 키/네트워크 로그온이 필요 없는 로컬 작업이다. 기존 온라인 백업·무결성 검사·14일 초과 파일 정리를 그대로 사용한다. 작업 중복은 IgnoreNew이며 missed schedule은 StartWhenAvailable이다. 수동 첫 실행 후 LastTaskResult와 실제 백업 파일을 확인한다.

## 수동 검증 (사용자·Claude, 아직 미완료)

- 등록 내용을 확인하고 Watchdog→Trader→설치한 경우 Dashboard를 시작한다. 최초 `/watchdog` ready=false가 동기화/펀딩/평가액 준비 뒤 true로 바뀌는지 기록한다. 별도 운영자 정지 유지, 확인 없는 재개/주문 없음도 확인한다.
- 재부팅 후 같은 사용자의 자격 증명 읽기, 지정한 서비스만 자동 시작, 로그, Watchdog DB 장애 알림 및 복구를 확인한다. 경량 설치는 화면 없이 감시·텔레그램과 저장된 정지 유지를 확인한다. 화면은 별도로 시작·인증·열기·수동 중지 후 두 서비스가 유지되고 오경보가 없는지 본다. 미설치면 화면 검사는 N/A로 명시한다. 기존 3서비스 설치는 종전 시작 유형을 대조한다. 바로가기에서 중복 시작 거부·권한 거부·UAC 취소와 제거 후 관리자 변경 보존도 확인한다.
- 합성/안전한 demo에서 **대상 Trader PID를 확인해 그 PID만** 강제 종료한다. 이름/프로세스 트리 종료는 하지 않는다. 재시작 후 준비 전 진입 차단과 동기화 뒤 준비, Watchdog 알림/복구를 첨부한다. 짧은 정상 재시작은 grace 안이면 알림 없이 끝나는 것이 정상이다.
- 반복 실패 시 설정 횟수 뒤 78/Stopped 및 알림/로그를 확인한다. 시험 뒤 위 수동 해제 절차를 따른다. 실 포지션이나 D103을 시험 대상으로 삼지 않는다.
- `./ops/windows/check.ps1 -DiskPath $DataPath -TimePeer $ApprovedNtpPeer` 출력 첨부: 절전 정책, w32tm 상태/source/마지막 동기화, 지정 peer와 대략 오프셋, 유선 연결, 서비스·백업 상태, 디스크 여유. peer 생략 시 오프셋은 미측정으로 표시한다. 시스템 설정은 변경하지 않는다.
- 이 PC의 사용자 관측: Free-running System Clock, 하루 약 +1.2초, demo 로컬 clock_limit_ms=5000. PR #75 뒤 부팅 약 6초에 ready=true, Telegram 폭주 없음. 해당 관측은 24시간 또는 M3-07 PASS를 뜻하지 않는다. D107 데모 전용 계정 지정 후에도 PASS 전략 보고서 조건은 남는다.

해제는 먼저 SCM에서 대상 서비스를 정상 중지하고 확인한 뒤 `./ops/windows/unregister.ps1 -Nssm $NssmPath`를 실행한다. 데이터·로그·백업·시작 기록은 남는다.
