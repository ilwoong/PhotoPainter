# AGENTS.md

이 파일은 이 저장소에서 작업하는 코딩 에이전트(Claude Code 등)를 위한 안내서다. `CLAUDE.md`는 `@AGENTS.md`로 이 파일을 불러오기만 하므로, 안내는 여기에만 적는다.

## 프로젝트 개요

Waveshare PhotoPainter(7색 e-ink 디지털 액자)에 넣을 이미지를 만드는 변환기다. 사진 폴더를 받아 기기 펌웨어가 읽을 수 있는 24비트 BMP로 일괄 변환한다. 변환기 본체는 `convert.py` 한 파일이고 의존성은 Pillow뿐이다.

`PLAN.md`의 수정 계획은 2026-12-03에 실기 확인까지 모두 끝났다. `PLAN.md`는 변환기의 사양과 그 근거를, `backlog.json`은 그 계획을 쪼갠 작업 목록과 실기 확인 기록(각 작업의 `note`)을 담는다. 코드를 고치기 전에 해당 작업과 `PLAN.md`의 해당 절을 먼저 읽는다.

## 명령

```bash
# 의존성: 따로 설치하지 않는다. uv run이 pyproject.toml·uv.lock대로 .venv를 만든다
uv sync    # 환경만 미리 만들 때

# 테스트 전체 / 단일 테스트
uv run python -m unittest discover -s tests
uv run python -m unittest discover -s tests -k <테스트 이름>

# 변환: dst-dir을 생략하면 <src-dir>/output에 저장한다
uv run convert.py <src-dir> [dst-dir] [--orientation auto|landscape]

# 작업 목록
node tools/backlog.mjs count
node tools/backlog.mjs check
```

- 테스트는 `tests/test_convert.py`의 `unittest`다. 린트와 빌드 설정은 없다. 시스템 Python에는 Pillow가 없을 수 있으니 `uv run`으로 실행한다. 의존성을 바꾸면 `pyproject.toml`을 고친 뒤 `uv lock`으로 `uv.lock`을 갱신해 함께 커밋한다.
- `sample/output/`은 `.gitignore` 대상이 아니라 커밋된 산출물이다. `sample/images`를 이 폴더로 변환하면 추적 중인 BMP를 덮어쓴다. 실험할 때는 다른 출력 폴더를 지정한다.

## 작업 목록(backlog) 다루기

`backlog.json`은 **직접 읽거나 고치지 않는다.** `.claude/`의 hookify 규칙이 이 파일에 대한 Read·Edit·Write·Grep을 차단한다. 유일한 통로는 `tools/backlog.mjs`다(Node 내장 모듈만 사용하므로 설치할 것이 없다).

```bash
node tools/backlog.mjs [list] [--status s1,s2|all] [--priority P1] [--category c] [--parent T-001] [--limit 20] [--offset 0]
node tools/backlog.mjs get <id>
node tools/backlog.mjs add --title "..." --category c [--priority P1] [--parent T-001] [--deps T-001.1,T-002] [--summary "완료: ..."]
node tools/backlog.mjs set <id> <status> [--note "..."]
node tools/backlog.mjs edit <id> [--title|--summary|--where|--doc|--deps|--priority|--category|--note ...]
```

- 명령을 생략하면 `list`이고, 기본으로 `in_progress`와 `todo`만 20건씩 보여 준다. 다른 상태는 `--status`로 지정한다.
- status: `todo`, `in_progress`, `blocked`, `needs_info`, `done`, `cancelled` / priority: `P0`~`P3` 또는 `null` / category: `convert`, `cli`, `test`, `docs`, `sample`, `hardware`.
- id는 상위 작업 `T-001`, 하위 작업 `T-001.1`의 두 단계뿐이다. 하위 작업 아래에는 추가할 수 없다.
- `summary`는 완료 조건이며 `완료:`로 시작한다(`add`·`edit`이 접두어를 자동으로 붙인다). 작업을 `done`으로 바꾸기 전에 `get`으로 이 조건을 확인한다.
- `done_at`은 `set`이 관리한다. `done`·`cancelled`로 바꾸면 오늘 날짜가 들어가고, 다시 열면 지워진다.
- `get`의 `doc` 필드는 그 작업의 근거가 되는 `PLAN.md` 절을 가리킨다. `deps`에는 선행 작업의 현재 상태가 함께 표시된다.
- 종료 코드: 사용법 오류는 2, `check` 실패는 1.
- `category`가 `hardware`인 작업은 실기 조작과 육안 확인이 필요해 사용자가 직접 수행한다. 에이전트는 준비물(표식 이미지, BMP)을 만들고 결과를 `note`에 기록하는 데까지만 맡는다.

## 변환 파이프라인

`convert.py`의 흐름은 `main()` → `parse_arguments()` → `run_batch()` → `apply_floyd_steinberg()`다.

1. `collect_inputs()`: 입력 폴더 바로 아래의 `.jpg`·`.jpeg`·`.png` 일반 파일만 파일명 순으로 고른다(확장자 대소문자 무시, 숨김 파일·심볼릭 링크·하위 폴더 제외).
2. `run_batch()`: 대소문자를 무시했을 때 출력 이름이 겹치는 입력은 변환 전에 모두 건너뛴다. 파일별 오류는 격리해 나머지를 계속 변환하고, 실패가 하나라도 있으면 종료 코드 1을 반환한다.
3. 파일 하나의 변환 순서: EXIF 보정(`ImageOps.exif_transpose`) → `to_rgb()`(투명 영역을 흰색 배경에 합성) → `orient_image()`(출력 크기 결정, `landscape`에서 세로 사진을 시계 방향 90도 회전) → `scale_image()`(여백 또는 채워 자르기) → 채도 보정(`SATURATION_FACTOR`) → `quantize_image()`(7색 Floyd–Steinberg 디더링 후 RGB로 복귀) → `save_bmp()`.
4. `save_bmp()`: 출력 폴더의 `.<이름>.tmp` 임시 파일에 저장한 뒤 `os.replace()`로 교체한다. 실패하면 기존 BMP를 보존하고 임시 파일을 지운다.

### 펌웨어가 정하는 제약

아래 값은 임의의 선택이 아니라 PhotoPainter 공개 펌웨어의 BMP 판독 코드(`GUI_ReadBmp_RGB_7Color`)가 요구하는 것이다. 바꾸면 기기에서 색이 틀리거나 표시되지 않는다.

- 팔레트는 검정 `#000000`, 흰색 `#FFFFFF`, 초록 `#00FF00`, 파랑 `#0000FF`, 빨강 `#FF0000`, 노랑 `#FFFF00`, 주황 `#FF8000`이다. 펌웨어는 픽셀의 RGB 값이 **정확히 일치할 때만** 그 색으로 판별한다. 주황은 `#FFA500`이 아니라 `#FF8000`이다.
- 양자화한 `P` 모드 이미지를 그대로 저장하면 안 된다. 반드시 `.convert('RGB')`를 거쳐 24비트 비압축 BMP로 저장한다.
- 해상도는 `800×480` 또는 `480×800`이다. 펌웨어는 가로가 세로보다 길지 않은 BMP를 스스로 90도 돌려 표시한다.
- SD 카드는 FAT32, 이미지는 카드 루트의 `pic/` 폴더에 둔다.

### 실기 확인으로 정해진 것

아래 값은 사용자가 기기에서 확인해 정한 것이다(사용자가 수정한 펌웨어, 버전 미상). 근거 없이 바꾸지 않으며, 바꾸면 실기 확인을 다시 요청한다.

- 회전·반전 보정은 필요 없고, `landscape`의 회전은 시계 방향 90도다. 가로 거치는 버튼과 USB가 아래, 세로 거치는 버튼과 USB가 오른쪽이다.
- 채도 배율 `SATURATION_FACTOR = 3`. 2.0~4.0을 비교해 정했다. 순색인 `colorbars.bmp`도 패널에서는 물빠져 보이므로, 그 이상의 발색은 변환기로 보정할 수 없다.
- `sample/output/`의 BMP는 현재 코드의 기본 옵션 출력이다. 변환 동작을 바꾸면 다시 만든다.

크기 맞추기의 한 픽셀 처리 같은 세부 규칙과 완료 기준은 `PLAN.md`에 있으니 거기서 확인한다.

## 문서 규칙

- 문서, 작업 제목, 도구 메시지는 한국어로 쓴다.
- `PLAN.md`와 backlog는 짝을 이룬다. 실기 확인 등으로 사양이 바뀌면 `PLAN.md`의 해당 문장·완료 기준과 관련 작업의 `summary`, 자동 테스트를 같은 단계에서 함께 고친다.
- 사용자에게 보이는 동작(옵션, 지원 형식, 요구 버전)이 바뀌면 `README.md`도 고친다.
