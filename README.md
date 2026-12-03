<p align="center">
  <img src="assets/logo.png" alt="Slidecast" width="96" height="96" />
</p>

<h1 align="center">Slidecast</h1>

<p align="center">
  self-contained HTML 슬라이드 덱을 누적·버전 관리하고, 갤러리에서 골라<br>
  풀스크린으로 재생하는 <b>서버리스 웹 뷰어</b>
</p>

덱을 누적/수정(버전)/삭제하고, 갤러리에서 선택해 풀스크린으로 재생한다. 그룹 관리,
짧은 URL alias, public 공유(`/p/{token}`), HTML/PDF 다운로드, 재생 하단 네비게이션을 지원한다.

- 배포 대상: AWS (리전 `us-east-1`), CloudFront + Cognito + API Gateway + Lambda + DynamoDB + S3
- 스택: React + Vite + TypeScript(뷰어), Python Lambda(백엔드), AWS CDK(IaC)
- 현재 버전은 갤러리 하단 footer에 표시된다(`viewer/package.json` 기준, 빌드 시 주입)

![Slidecast 갤러리](assets/screenshot-gallery.png)

## 아키텍처

<p align="center">
  <img src="assets/architecture.png" alt="Slidecast 아키텍처" width="100%" />
</p>

- ALB/퍼블릭 인바운드 없음. S3는 완전 프라이빗, CloudFront OAC로만 접근.
- `/api`는 전부 Cognito JWT authorizer 뒤. 뷰어는 id_token을 Bearer로 전송.
- **덱 객체는 CloudFront로 직접 서빙되지 않는다** (v1.1.0): `/slides|/thumbnails|/pdfs`
  직접 접근은 403이며, 재생·썸네일·다운로드는 전부 JWT 뒤 API가 발급하는
  단기 presigned URL로만 제공된다. 공개 스냅샷(`/public/{token}/`)만 예외.
- 덱은 버전 관리: `slides/{deckId}/v{n}/index.html`, `thumbnails/{deckId}/v{n}.png`.
- 버전 번호는 단조 증가(`max(n)+1`) — 롤백 후 재업로드해도 이전 버전을 덮어쓰지 않음.
- 버전 레코드는 API가 업로드 시점에 생성(권위), 썸네일 Lambda는 파생 필드만
  조건부 UpdateItem으로 원자 갱신한다(전체 아이템 덮어쓰기 없음).
- 썸네일 Lambda(신뢰 불가 HTML을 Chromium으로 실행)는 최소 권한으로 동작한다.

## 구성 요소

| 경로 | 역할 |
|------|------|
| `infra/` | AWS CDK (Python) 스택 — S3, CloudFront, Cognito, API GW, Lambda, DDB |
| `lambdas/api/` | HTTP API 핸들러 (목록/업로드/버전/롤백/소프트·하드 삭제/복원) |
| `lambdas/thumbnail/` | S3 이벤트 → Chromium 헤드리스 첫 화면 캡처 (컨테이너 이미지 Lambda) |
| `shared/deck_model.py` | 불변 덱/버전 데이터 모델 (API·썸네일·스킬 공용) |
| `viewer/` | React + Vite + TS SPA (다크 시네마틱) |
| `skill/slidecast-append/` | Claude Code 로컬 스킬 — AWS 자격증명으로 직접 S3+DDB 업로드/버전/삭제 |

## 데이터 모델

DynamoDB 단일 테이블(`SlideDecks`)에 덱·그룹·alias/public 예약을 함께 담는다.

- **덱**: 제목·태그·그룹·alias·공유 토큰·상태(active/archived)·버전 이력을 하나의 아이템으로 관리.
- **그룹 / alias / public 토큰**: 별도 예약 아이템과 조건부 쓰기로, 동시 요청에도 중복 없이 유일하게 확보한다.
- **GSI 2개**: 갤러리 최신순 정렬, alias 유일성·리졸브(sparse).

## 그룹 · alias · 짧은 URL

- **그룹**: 덱은 최대 1개 그룹(폴더식)에 속한다. 갤러리 좌측 사이드바에서 전체/미분류/그룹별
  필터. 그룹 삭제 시 소속 덱은 미분류로 이동(덱 보존).
- **alias**: 덱마다 기억하기 쉬운 짧은 슬러그(예: `roadmap`)를 부여. `https://<도메인>/s/{alias}`로
  접속하면 로그인 후 현재 버전이 풀스크린 재생된다. 예약어(`api, slides, thumbnails, s, assets, web`)와
  중복은 거부된다. (로그인 사용자 전용 — 공유 링크도 로그인 필요.)
- **검색**: 제목·태그·alias를 매칭하며 그룹 필터와 결합된다.
- **날짜**: 카드·버전 목록은 `YYYY-MM-DD`로 표기(슬라이드 HTML 원본은 미변경).

## Public 공유 · 다운로드

- **공유**: 덱 카드의 "공유" 버튼 → 모달에서 공개 토글. ON 시 추측 불가 토큰이 발급되고
  `https://<도메인>/p/{token}`을 **로그인 없이** 열면 그 덱의 공개 스냅샷이 풀스크린 재생된다.
  공유 시점 현재 버전 HTML을 `public/{token}/index.html`로 복사(no-cache). OFF 시 복사본·토큰·예약
  삭제로 링크 즉시 무효화, 재공개 시 새 토큰. 수정본은 "재발행"으로만 반영(같은 토큰 유지 —
  누적 조회수도 그대로 보존).
- **다운로드**: 로그인 사용자가 카드/버전 메뉴에서 원본 `.html` 또는 PDF 다운로드. PDF는 업로드 시
  썸네일 Lambda가 사전 생성(`pdfs/{deckId}/v{n}.pdf`). 프라이빗 S3 → presigned URL(attachment, 300s)로만
  제공. PDF 미준비면 옵션 비활성(생성 완료 시 자동 활성화). 공개 페이지에는 다운로드 없음(보기 전용).
- **PDF 품질** (v1.2.0): 화면과 픽셀 동일한 슬라이드 스크린샷 페이지 위에
  ① 클릭 가능한 하이퍼링크 주석과 ② 보이지 않는 텍스트 레이어(한글 포함 선택·검색·복사
  가능)를 얹는다. 화면에서 숨겨진 텍스트(clip/transparent 등)는 레이어에서 제외된다.

## 갤러리 로딩 (v1.2.0)

- 목록 API는 덱당 현재 버전 요약만 반환하고, 공유 덱 조회수는 BatchGetItem으로
  일괄 조회한다 — 덱 수에 비례해 느려지던 첫 로딩 병목 제거.
- SPA는 마지막 목록을 sessionStorage에 캐시(10분 TTL)해 로그인 직후 즉시 그리고
  백그라운드로 재검증한다. 썸네일은 lazy 로드(만료 시 1회 자동 재발급).

## 조회 트래킹

- 공개 링크를 열 때마다 총 조회수와 일별 조회수가 누적된다. 동시 접속에도 누락 없이 세며,
  집계가 실패해도 재생은 정상 동작한다.
- 공유 모달에서 총 조회수와 일별 막대그래프를 보고, CSV/JSON으로 내보낼 수 있다. 갤러리 카드에는
  공개 덱의 조회수 배지가 표시된다. 조회 통계는 로그인 사용자만 볼 수 있다(공개 뷰어엔 미노출).
- **알려진 한계**: 링크 프리뷰·검색 크롤러 등 봇 조회도 포함된다(순수 사람 조회수 아님).
  세션 기반 중복 제거는 없으며 시각은 UTC 기준.

## 재생 하단 네비게이션

- 전체화면 재생 중 화면 하단에 이전/다음 버튼과 `현재 / 전체` 페이지 표시가 오버레이된다.
  하단 콘텐츠를 가리지 않도록 반투명으로 항상 떠 있고, 마우스를 올리면 진해진다. 기존
  키보드·스와이프·ESC 동작은 그대로다.
- 슬라이드는 샌드박스 iframe에서 실행되므로, 뷰어와 슬라이드는 `postMessage`로만 통신한다
  (부모 오리진·토큰 접근 차단은 유지). 표준 구조(`.slide`)를 쓰는 덱은 업로드 시 또는
  `scripts/patch-decks-nav.py`로 이 연동이 자동 주입되며, 응답하지 않는 덱은 오버레이를
  렌더하지 않아 오작동이 없다.

## API (요약)

- 덱: `GET /api/decks?status=&group=`, `GET|PUT|DELETE /api/decks/{id}`,
  `PUT /api/decks/{id}/current|group|alias`, `POST /api/decks/{id}/restore`
- 그룹: `GET|POST /api/groups`, `DELETE /api/groups/{groupId}`
- alias 리졸브: `GET /api/resolve/{alias}`
- 공유: `PUT|DELETE /api/decks/{id}/share`, `POST /api/decks/{id}/share/republish`
- 다운로드: `GET /api/decks/{id}/download?format=html|pdf&version={n}` (presigned)
- 조회 통계: `GET /api/decks/{id}/views`, `GET /api/decks/{id}/views/export?format=csv|json` (GET 전용)
- 공개(**무인증** — 유일한 무인증 라우트): `GET /api/public/{token}` → `{title, htmlUrl}`만 반환
- 그 외 모든 `/api`는 Cognito JWT authorizer 뒤.
- 클라이언트 라우팅(`/s/{alias}`, `/p/{token}`)은 CloudFront Function(viewer-request)이
  확장자 없는 비-`/api` 경로를 `/index.html`로 재작성해 SPA가 처리한다(API 404를 마스킹하지 않음).

## 배포 순서

전제: 배포 호스트에 Docker 필요(썸네일 Lambda가 컨테이너 이미지). AWS 프로파일 CDK bootstrap 완료.

```bash
# 1) 인프라 배포 (S3, CloudFront, Cognito, API, Lambda, DDB)
#    shared layer + thumbnail 빌드 자산을 복사한 뒤 cdk deploy
./scripts/deploy.sh

# 2) Cognito 로그인 사용자 생성 (셀프 가입 비활성 — 관리자가 수동 생성)
./scripts/create-user.sh you@example.com

# 3) 뷰어 빌드 + S3 배포 + CloudFront 무효화 + Cognito 콜백 URL 설정
./scripts/deploy-viewer.sh
```

`scripts/deploy-viewer.sh`는 CloudFront 도메인을 알아야 하는 Cognito callback/logout
URL을 배포 후 자동으로 설정한다(합성 시엔 localhost placeholder).

## Claude Code 로컬 스킬 (slidecast-append)

이 스킬은 [Claude Code](https://claude.com/claude-code)의 로컬 스킬로, 웹 UI 대신
개발 환경에서 html-slide로 만든 덱을 갤러리에 바로 반영한다(API 인증을 거치지 않고
AWS 자격증명으로 S3+DynamoDB에 직접 쓴다 — 본인 개발 워크플로우 전용). Claude Code가
`skill/slidecast-append/`를 스킬로 인식해 자연어로 호출할 수 있으며, 아래처럼 직접 실행할
수도 있다.

3d-slide 스킬로 만든 덱(three.js/WebGL 단일 HTML)도 같은 방법으로 올린다. 이 덱은 로컬에서
썸네일을 찍지 않고, 썸네일 Lambda가 런타임의 캡처 모드로 표지와 beat별 PDF를 만든다. 뷰어 하단의
이전/다음 버튼은 3d-slide 런타임에 내장된 브리지로 동작하며, 브리지가 없는 예전 빌드에는 업로드할 때
브리지를 덧붙인다. 웹 UI로 예전 빌드를 올리면 브리지가 붙지 않으므로, 현재 3d-slide로 다시 빌드해서 올린다.

```bash
export AWS_PROFILE=<your-profile> AWS_REGION=us-east-1 AWS_DEFAULT_REGION=us-east-1
export BUCKET_NAME=<cdk-outputs의 BucketName>
python3 -m playwright install chromium   # 최초 1회 (로컬 썸네일 캡처용)

# 신규/수정 업로드 (파일명 슬러그가 기존 덱과 같으면 새 버전으로 추가)
# --group: 그룹 배정(없으면 자동 생성), --alias: 짧은 URL 슬러그(예약어/중복 거부)
python3 skill/slidecast-append/slidecast_append.py deck.html --title "제목" --tags biz,2026 --group Marketing --alias roadmap

# 롤백 / 소프트 삭제 / 영구 삭제
python3 skill/slidecast-append/slidecast_append.py --rollback <deckId> <n>
python3 skill/slidecast-append/slidecast_append.py --delete <deckId>
python3 skill/slidecast-append/slidecast_append.py --delete <deckId> --hard

# 그룹 관리
python3 skill/slidecast-append/slidecast_append.py --new-group "Marketing"
python3 skill/slidecast-append/slidecast_append.py --del-group marketing

# public 공유 (발급된 /p/{token} 링크 출력) / 공유 해제
python3 skill/slidecast-append/slidecast_append.py --share <deckId>
python3 skill/slidecast-append/slidecast_append.py --unshare <deckId>

# 공개 링크 조회수 확인(총계 + 일별)
python3 skill/slidecast-append/slidecast_append.py --views <deckId>
```


### 선택 옵션: 서명 쿠키 게이트(SSO)와 Docker 없는 재배포

인프라 스택은 두 가지 환경변수 옵션을 지원합니다. 둘 다 비워 두면 기존과 동일하게 동작합니다.

**서명 쿠키 게이트.** 조직 SSO 앞단(외부 서명 서비스가 CloudFront 서명 쿠키를 발급하는 구성)
뒤에 사이트 전체를 두려면, 서명 키 자료는 스택 밖에서 준비하고 스택에는 키 그룹 ID와
리다이렉트 페이지·스크립트가 든 디렉터리만 알려 줍니다.

```bash
export SLIDECAST_SSO_GATE_DIR=/path/to/gate-assets   # error/403.html 과 js/<handler>.js 만 포함
export SLIDECAST_SSO_KEY_GROUP_ID=<cloudfront-key-group-id>
```

- 기본 동작과 `/api/*` 모두 해당 키 그룹의 서명 쿠키를 요구합니다. 쿠키가 없으면 403이 되고
  CloudFront가 `/error/403.html`을 돌려주며, 그 페이지가 `/js/` 아래 스크립트(쿠키 없이 제공)로
  서명 서비스에 다녀옵니다.
- 게이트 디렉터리는 자산 버킷에 prune 없이 배포되므로 업로드된 덱은 건드리지 않습니다.
  `scripts/deploy-viewer.sh`의 `--delete`도 `error/`, `js/`를 제외합니다.
- 공개 공유 경로(`/p/{token}`)도 게이트 뒤로 들어갑니다. 게이트 사용자만 열 수 있습니다.

**공개 공유 뷰어(게이트와 함께 생성).** 게이트를 켜면 메인 도메인의 공유 링크도 SSO 뒤로
들어가므로, 공유 전용 두 번째 배포가 함께 만들어집니다. 이 배포는 `/p/{token}` 뷰어, 번들,
`/public/` 스냅샷, `/api/public/*` 조회만 통과시키고 나머지는 엣지에서 403 으로 거절합니다.
스택 출력 `PublicShareDomain` 을 `scripts/deploy-viewer.sh` 가 읽어 `VITE_PUBLIC_SHARE_ORIGIN`
으로 뷰어에 주입하고, 공유 창의 링크는 이 도메인으로 만들어집니다. 토큰 공간이 같아 기존
링크는 두 도메인 어디서든 그대로 동작합니다. 끄려면 `SLIDECAST_PUBLIC_SHARE_DIST=0`.

**커스텀 도메인.** 별칭을 콘솔에서 붙이면 다음 `cdk deploy`가 되돌립니다. 스택이 관리하도록
환경변수로 넘기세요. 인증서는 us-east-1 ACM에 미리 발급하고, DNS 레코드는 별도로 관리합니다.

```bash
export SLIDECAST_DOMAIN_NAME=slides.example.com
export SLIDECAST_CERTIFICATE_ARN=arn:aws:acm:us-east-1:<account>:certificate/<id>
```

**Docker 없는 재배포.** 썸네일 Lambda는 컨테이너 이미지라 평소엔 Docker가 필요합니다. 인프라만
바꿀 때는 이미 게시된 이미지를 그대로 참조할 수 있습니다. 값은 Lambda 콘솔의 Image URI에서
저장소 이름과 태그를 읽습니다.

```bash
export SLIDECAST_THUMB_IMAGE_REPO=cdk-hnb659fds-container-assets-<account>-us-east-1
export SLIDECAST_THUMB_IMAGE_TAG=<image-tag>
```

## 테스트

```bash
python3 -m pytest tests/ -q        # 백엔드/인프라/스킬 (moto 목킹)
cd viewer && npx vitest run        # 뷰어 유닛 테스트
cd viewer && npx tsc --noEmit      # 타입체크
```

## 보안 노트

- S3는 완전 비공개(`BLOCK_ALL`) + OAC + TLS 강제, Cognito 셀프 가입 비활성, 모든 `/api`는 JWT 보호.
- 업로드 HTML은 `sandbox="allow-scripts"`(same-origin 제외) iframe에서 실행 — 부모 오리진·토큰 접근 차단.
- 인증 토큰은 sessionStorage(탭 세션 한정)에 보관.
- 소규모/단일 운영자 사용을 전제로 설계됐다. v1.1.0부터 덱 객체는 presigned URL
  뒤로 이동해 URL 추측에 의한 비공개 덱 열람이 차단됐다. 버전 이력은
  [CHANGELOG.md](CHANGELOG.md) 참조.

## 라이선스

[MIT License](LICENSE) © 2026 Jesam Kim
