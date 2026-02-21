# DCInside MCP Bridge

`items_trending.jsonl` 상위 항목을 기반으로 DCInside 모바일 글쓰기를 자동화하는 MCP 서버입니다.

## 1) 설치

```powershell
npm.cmd install
```

## 2) 실행

```powershell
npm.cmd run dev
```

빌드 실행 시:

```powershell
npm.cmd run build
npm.cmd start
```

## 3) MCP 툴 순서

1. `dc_mobile_login` (`code`, `password`, `sessionId`)
2. `dc_create_post_from_trending` (`galleryId`, `subject`, `sessionId`, `filePath`, `maxItems`)

HTML 파일 기반 게시:

- `dc_create_post_from_html_file` (`galleryId`, `subject`, `htmlPath`, `sessionId`)

원샷 자동화(파이프라인 실행 + 게시):

- `dc_run_reddit_pipeline_and_create_post`

직접 본문을 줄 경우:

- `dc_create_post`

삭제 시:

- `dc_delete_post` (`confirm="DELETE"`, 기본 `dryRun=true`)

## 4) 예시 파라미터

- `galleryId`: 갤러리 ID
- `subject`: `[LLM Watchtower] 2026-02-15 트렌드 요약`
- `filePath`: `items_trending.jsonl`
- `maxItems`: `10`

## 주의

- 로그인 쿠키(jar)는 서버 메모리에만 저장됩니다.
- 민감정보(ID/PW, 쿠키)는 로그에 출력하지 마세요.
- 자동 게시 전 `dryRun` 또는 테스트 갤러리에서 먼저 검증하세요.

## Reddit 1~15 자동 요약 파이프라인

`dc_reddit_digest_pipeline.py`가 아래를 수행합니다.

1. (옵션) `main_v6.py` 실행
2. `items_trending.jsonl`에서 Reddit 항목 상위 15개 추출
3. 원문/댓글 수집
4. GPT 한국어 요약(본문 5줄 이내, 댓글 분위기 5줄 이내)
5. 요약 PNG 생성
6. 단순 태그(`p`, `a`, `br`) 기반 HTML 생성

사전 설치:

```powershell
pip install openai pillow requests
```

캡처 이미지(실제 Reddit 화면) 사용 시:

```powershell
pip install playwright
python -m playwright install chromium
```

API 키 설정(코드에 직접 입력 금지):

```powershell
Copy-Item .env.example .env
```

`.env` 파일에서 `OPENAI_API_KEY` 값을 설정하세요. (`.gitignore`에 의해 커밋 제외)

DC 본문에 캡처 이미지도 보이게 하려면(선택):

- `.env`에 `IMGBB_API_KEY=...` 추가
- 실행 시 `--upload-images` 사용

실행 예시:

```powershell
python dc_reddit_digest_pipeline.py --run-main-v6 --max-items 15
```

스크린샷 우선 모드(추천):

```powershell
python dc_reddit_digest_pipeline.py --run-main-v6 --max-items 15 --image-mode screenshot
```

DC 게시용(공개 이미지 URL 포함) 생성:

```powershell
python dc_reddit_digest_pipeline.py --run-main-v6 --max-items 15 --image-mode screenshot --upload-images
```

Selenium 반자동 등록(최종 등록은 수동):

```powershell
pip install selenium
python dc_post_assist_selenium.py --max-items 15 --image-mode screenshot --gallery-id chatgpt --wait-login

python dc_post_assist_selenium.py --max-items 15 --image-mode screenshot --gallery-id chatgpt --run-main-v6

python dc_post_assist_selenium.py --max-items 15 --image-mode screenshot --gallery-id chatgpt --skip-pipeline
```

기본 이미지 삽입은 `upload` 모드입니다. (`paste` 모드는 편집기 HTML에 긴 data URL(base64)이 들어갈 수 있어 기본 비활성)

옵션(로그인 세션 유지 프로필 사용):

```powershell
python dc_post_assist_selenium.py --max-items 15 --image-mode screenshot --gallery-id chatgpt --wait-login --user-data-dir "C:\Users\<USER>\AppData\Local\Google\Chrome\User Data" --profile-directory "Default"
```

산출물:

- 로컬 확인용: `dc_digest_output/digest_all.html`
- DC 게시용: `dc_digest_output/digest_for_dc.html`

산출물:

- `dc_digest_output/digest_all.html`
- `dc_digest_output/posts/rank_01.html` ... `rank_15.html`
- `dc_digest_output/images/rank_01.png` ... `rank_15.png`
- `dc_digest_output/manifest.json`
