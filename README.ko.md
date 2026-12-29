<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/hero-light.svg">
    <img src="./assets/readme/hero-light.svg" width="100%" alt="cubrid-workenv: CUBRID 소스 워크트리마다 독립 호스트 실행 환경을 구성하는 도구">
  </picture>
</p>

<p align="center"><a href="./README.md">English</a> · <strong>한국어</strong></p>

`cubrid-workenv`는 CUBRID 소스 워크트리마다 독립된 호스트 환경을 준비해 포트, 공유 메모리 키, 유닉스 소켓, DB 레지스트리 충돌을 막는다. 초기화 뒤에는 평소처럼 네이티브 `cubrid`와 `csql` 명령을 쓴다.

## 동작 방식

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/how-it-works-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/how-it-works-light.svg">
    <img src="./assets/readme/how-it-works-light.svg" width="100%" alt="cub-workenv init이 포트·SHM 키·짧은 TMP 소켓 경로를 할당하고 .cub-workenv와 env.sh를 만든 뒤 읽기 전용 doctor/status와 미리보기 기반 reset/prune/gc로 관리하는 흐름">
  </picture>
</p>

초기 `cub-workenv init`은 공유 호스트 할당 레지스트리(기본 `${XDG_STATE_HOME:-$HOME/.local/state}/cub-workenv`)를 잠그고 고유한 master/broker 포트, SysV 공유 메모리 키, 짧은 `/tmp/cwe-<uid>/<hash>` 소켓 디렉터리를 배정한다. 그다음 `.cub-workenv/` 아래 설정 파일과 `env.sh`, 그리고 `--no-db`를 주지 않았다면 `testdb`까지 만든다. 평소 `source .cub-workenv/env.sh`는 상속된 `CUBRID*` 변수를 정리하고 일치하는 선택 값만 빠르게 불러오며, 전체 진단은 읽기 전용 `doctor`와 `status`가 맡는다. 정리 명령(`unregister-db`, `clean-sockets`, `reset`, `reset-all`, `prune`, `gc`, `deinit`)은 기본적으로 미리보기만 출력하고 `--apply`를 줄 때만 상태를 바꾼다.

## 빠른 시작

**Linux, Python 3.10+, Bash**, 그리고 [uv](https://docs.astral.sh/uv/)가 필요하다. 먼저 CUBRID를 전용 디렉터리에 빌드·설치한다(`--preset`은 빌드 라벨 기록용이다). `just --choose`로 레시피 목록을 보거나 다음 순서로 설치·초기화한다.

```sh
just sync
cub-workenv init --worktree /path/to/source \
  --install /path/to/dedicated/install --preset debug_gcc
source /path/to/source/.cub-workenv/env.sh
```

이후 네이티브 명령을 그대로 실행한다.

```sh
cubrid server start testdb
csql -C -u dba -c 'select 42;' testdb
cubrid server stop testdb
```

`just install`은 `just sync`의 별칭이다(`uv tool install --reinstall .` 실행, 이 저장소의 기존 심볼릭 링크만 교체). 필요하면 `~/.local/bin`을 `PATH`에 추가하거나 `CUB_WORKENV_BIN_DIR`/`UV_TOOL_BIN_DIR`로 경로를 바꾼다. 저장소의 `bin/cub-workenv`를 직접 실행해도 된다. PL은 초기화 시 `--java-home`이나 `JAVA_HOME`을 주지 않으면 설치본의 기본 Java를 쓴다.

## 검증 결과

<p align="center">
  <img src="./assets/readme/worktrees.svg" width="100%" alt="각자 전용 설치본과 별도 물리 testdb를 쓰는 두 워크트리: A는 111을 읽고 B는 222를 읽음">
</p>

[공존 검증 기록](tests/evidence/ticket09-coexistence/results.json)(Linux, CUBRID `11.5.0.2635-30043f4`, 커밋 `30043f492225c8350aa15455dc329c87227b5fdf`, Java 8)에서 워크트리 A는 `111`, B는 `222`를 같은 이름의 별도 물리 `testdb`에서 csql과 JDBC로 읽었다. A의 서버와 브로커를 멈춘 뒤에도 B는 정상 동작했다. 자세한 내용은 [검증 보고서](docs/evidence/ticket09-workflow.md)에 있다.

| 평가 항목 | 기록된 결과 |
| --- | --- |
| 독립 실행 환경 | A 서버·브로커 중지 후에도 B의 csql, JDBC, PL이 유지됨. [공존 근거](tests/evidence/ticket09-coexistence/results.json) |
| 환경 선택 | A에서 B로 전환 시 의도한 인스턴스가 선택되고, 반복 진입 시 초기화와 전체 진단을 생략함. [로더 근거](docs/evidence/ticket07-environment.md) |
| 물리 저장소 배타 접근 | 경합하는 서버·스탠드얼론 오픈이 거부되었고 정상 종료 후 순차 재사용됨. [네이티브 근거](tests/evidence/ticket09-shared/results.json) |
| 읽기 전용 진단 | 보호 대상 파일 해시, 실행 중 PID, 소켓 메타데이터가 바뀌지 않음. [Doctor 근거](tests/evidence/ticket09-doctor/results.json) |
| DB 수명 주기 | 워크트리를 지워도 외부 data/log/LOB 저장소가 보존됨. [수명 근거](tests/evidence/ticket09-lifetime/results.json) |

위 결과는 기록된 리비전 기준이며 이후 모든 빌드를 보증하지 않는다. 당시 소스 빌드의 `ctest`는 **No tests were found**를 출력했고, 일부 CLI 테스트는 네이티브 유틸리티를 stub 처리한다.

## 명령어

| 명령어 | 역할 |
| --- | --- |
| `init` | [환경 준비](docs/workflow.md#first-use); `--no-db`로 `testdb` 생성 보류 |
| `create-db NAME` | [DB 추가](docs/database-selection.md); `--path`로 외부 저장소 지정 |
| `unregister-db` | 물리 저장소 삭제 없이 [DB 등록·영수증 제거 미리보기](docs/database-selection.md); `--prune-missing` 지원 |
| `env` | 준비된 환경을 불러오고 선택 값을 점검하는 [Bash 스크립트 출력](docs/workflow.md#first-use) |
| `switch-preset` | 유휴 상태 워크트리를 [다른 전용 설치본·프리셋으로 전환](docs/workflow.md#first-use) |
| `status` (`list`) | 상태 변경 없이 `allocations.json`의 [활성·휴면 워크엔브 요약](docs/doctor.md#host-wide-status-status)(`--active`, `--dormant`, `--json`, `just status`) |
| `doctor` | 상태 변경 없이 [선택·저장소·소유권 점검](docs/doctor.md)(`--json`은 schema-1 JSON) |
| `clean-sockets` | 워크트리 TMP 디렉터리의 [미연결 잔여 소켓 제거 미리보기](docs/doctor.md) |
| `reset` / `reset-all` | 재초기화를 위한 [포트·SHM 할당 해제 미리보기](docs/reset.md) |
| `prune` | 사라진 연결 워크트리 등록과 유휴 할당 [정리 미리보기](docs/prune.md) |
| `gc` | `allocations.json`의 [삭제·고아 할당 회수 미리보기](docs/prune.md); `--clean-tmp`로 미연결 소켓·빈 TMP 삭제 |
| `deinit` | [단일 워크트리 할당 해제 미리보기](docs/reset.md)(`--remove-dir`는 빈 `.cub-workenv` 제어 파일 제거) |

```sh
cub-workenv create-db example --worktree /path/to/source
cub-workenv doctor --worktree /path/to/source \
  --install /path/to/dedicated/install --preset debug_gcc
```

상태를 바꾸는 정리 명령은 비활성·잠금 검사 후 `--apply`가 있을 때만 실행된다. 실행 중인 프로세스를 종료하거나 물리 DB 저장소를 지우지 않는다.

## 배경

Git은 워크트리별로 소스 파일을 나누지만 master·broker 포트, 공유 메모리 키, DB 레지스트리, 유닉스 소켓 경로, 설치본 내부 PL 정보 파일 같은 OS 자원은 여전히 공유한다. 셸에 남은 변수가 워크트리 B의 명령을 워크트리 A의 서버로 잘못 연결할 수 있다. 충돌 구조는 [소스 조사 문서](docs/handoff-instance-isolation.md)에, 기존 direnv 로더가 디렉터리 진입마다 느렸던 원인은 [설계 인터뷰](.scratch/workenv/design-interview.md#existing-tooling-facts)에 기록했다.

| 접근 방식 | 트레이드오프 |
| --- | --- |
| 환경을 하나씩 순차 실행 | 실행마다 멈추고 전환해야 하며 긴 테스트가 다른 작업을 막음 |
| 호스트 환경을 수동 설정 | 워크트리마다 설치본·레지스트리·포트·IPC 키·소켓을 직접 조율해야 함 |
| 별도 컨테이너 사용 | 네임스페이스는 분리되지만 마운트·저장소를 컨테이너 워크플로로 관리해야 함 |

`cubrid-workenv`는 네이티브 `cubrid`·`csql`을 그대로 쓰면서 호스트 자원 설정을 자동화하고, 최초 준비와 평소 셸 진입을 분리한다. 풀 범위, 저장소 기본값, direnv 연동, 수동 복구 절차는 [전체 워크플로](docs/workflow.md)를 참고한다.

## 범위와 한계

- **협력적 호스트 설정.** 함께 쓰는 워크엔브는 같은 할당 네임스페이스를 공유해야 한다. 중지된 환경도 할당을 유지하며, 초기화 시 점유 여부만 점검할 뿐 지속적인 OS 예약이나 샌드박스는 아니다.
- **제한된 진단 가시성.** 권한, PID 재사용, 네임스페이스 경계 때문에 소유권 검사가 제한된다. `doctor` 결과는 원자적 스냅샷이나 런타임 임대가 아니다.
- **제한된 네이티브 잠금 검증.** 네이티브 잠금이 켜진 순차 독립 오픈만 확인했다. 동시 첫 오픈 경합, 잠금 비활성화, 크래시 복구, 네트워크 파일시스템은 미검증 상태다.
- **서비스·JDK 범위.** Linux의 서버 1대, `workenv` 브로커 1개, 유닉스 소켓 기반 PL만 다룬다. Java 21은 이전 실험에서 PL 기동에 실패했다. HA, CUBRID Manager, 컨테이너(`cubrid-box`)는 범위 밖이다.
- **수동 복구와 유한 자원 풀.** 실패한 초기화는 단계·할당·로그·DB 흔적을 그대로 남기며 자동 복구나 백업은 없다. 워크트리 이동·이름 변경은 지원하지 않고 유닉스 소켓 경로에는 길이 제한이 있다. [회수](docs/allocation-reclamation.md)와 [워크트리 제거](docs/database-lifetime.md) 문서를 참고한다.
- **호스트 종속 진입 시간.** 기록된 진입 시간은 관찰값이며 SLA가 아니다. [측정 시간과 한계](docs/evidence/ticket07-environment.md#timings-and-limits)를 참고한다.

## 개발과 라이선스

CLI 테스트 실행:

```sh
python3 -m unittest discover -s tests -v
```

주요 문서: [워크플로](docs/workflow.md), [DB 선택](docs/database-selection.md), [doctor](docs/doctor.md), [reset](docs/reset.md), [prune](docs/prune.md), [할당 회수](docs/allocation-reclamation.md), [네이티브 잠금 실험](experiments/native-db-exclusion/README.md), [명세](.scratch/workenv/spec.md), [인수인계](HANDOFF.md).

향후 제안(미구현): 보유 워크트리 수별 준비 완료 환경 로딩 벤치마크, 중단된 초기화와 동시 첫 오픈 경합 복구 테스트 확대.

이 저장소에는 별도의 `LICENSE` 파일이 포함되어 있지 않다.
