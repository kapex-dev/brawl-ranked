# 경쟁전 전적 (무료 링크 버전)

GitHub Actions가 10분마다 기록을 모으고, GitHub Pages가 대시보드를 띄워줌. 전부 무료고 노트북을 켜둘 필요가 없음.

```
GitHub Actions (10분마다) → RoyaleAPI 프록시 → 브롤 API
        ↓ docs/data.json에 누적 커밋
GitHub Pages → https://<아이디>.github.io/<저장소이름>/
```

## 세팅 (한 번만)

1. **저장소 만들기:** github.com → New repository → 이름 예: `brawl-ranked` → **Public** → Create
   (무료 계정은 Public이어야 Pages가 됨. 공개되는 건 경쟁전 기록뿐이고 키는 공개 안 됨)
2. **파일 올리기:** 저장소에서 "uploading an existing file" → 이 폴더 안의 파일/폴더를 전부 드래그
   (`.github` 폴더 꼭 포함. 안 보이면 탐색기 보기 → 숨긴 항목 체크) → Commit changes
3. **키 등록:** Settings → Secrets and variables → Actions → New repository secret
   - Name: `BS_API_KEY`
   - Secret: 브롤 API 토큰 (키 IP는 `45.79.218.79`)
4. **Pages 켜기:** Settings → Pages → Source: Deploy from a branch → Branch: `main`, 폴더: `/docs` → Save
5. **첫 수집:** Actions 탭 → (워크플로 활성화 버튼이 뜨면 누르기) → `collect` → Run workflow
6. 1~2분 뒤 `https://<아이디>.github.io/brawl-ranked/` 접속 → 이 링크를 친구들한테 공유

## 알아둘 것
- 10분 주기는 GitHub 사정에 따라 10~30분씩 밀릴 수 있음. 25판 안에서만 챙기면 되니까 보통 문제 없음.
- 새 기록이 있을 때만 커밋함.
- 공개 저장소의 예약 실행은 저장소에 60일 동안 활동이 없으면 꺼질 수 있음. 꺼지면 Actions 탭에서 다시 켜면 됨.
- 사람 추가/삭제: `config.json`의 `players` 수정
- 수집이 실패하면 대시보드 위에 빨간 줄이 뜨고 맨 아래 "수집 기록"에 이유가 나옴.
- 경쟁전 판이 안 잡히면 수집 기록의 `로그 타입:`을 보고 `config.json`의 `ranked_types`를 고치기 (`ranked`는 일반 트로피전).
