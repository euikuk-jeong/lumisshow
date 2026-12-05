"""admin_people 라우터 테스트 — ai.db 인물/얼굴/잡 API."""

import os

import aiosqlite
import numpy as np
import pytest_asyncio


async def _seed_faces(count: int = 3) -> list[int]:
    """ai.db에 테스트 얼굴 행 삽입 (워커 역할 대행). face_id 목록 반환."""
    from backend.models.ai_database import _ai_db_path

    ids = []
    async with aiosqlite.connect(_ai_db_path()) as db:
        for i in range(count):
            cur = await db.execute(
                "INSERT INTO faces (photo_path, bbox, det_score, embedding) VALUES (?, ?, ?, ?)",
                (f"2024/photo_{i}.jpg", "[0,0,10,10]", 0.9, b"\x00" * 8),
            )
            ids.append(cur.lastrowid)
        await db.commit()
    return ids


async def _seed_faces_with_embeddings(vectors: list[list[float]]) -> list[int]:
    """임베딩 값을 직접 지정해 ai.db에 얼굴 삽입 (유사도 검색 테스트용)."""
    from backend.models.ai_database import _ai_db_path

    ids = []
    async with aiosqlite.connect(_ai_db_path()) as db:
        for i, vec in enumerate(vectors):
            cur = await db.execute(
                "INSERT INTO faces (photo_path, bbox, det_score, embedding) VALUES (?, ?, ?, ?)",
                (f"2024/photo_{i}.jpg", "[0,0,10,10]", 0.9,
                 np.asarray(vec, dtype=np.float32).tobytes()),
            )
            ids.append(cur.lastrowid)
        await db.commit()
    return ids


async def _seed_match(face_id: int, person_id: int, score: float = 0.8) -> None:
    from backend.models.ai_database import _ai_db_path

    async with aiosqlite.connect(_ai_db_path()) as db:
        await db.execute(
            "INSERT INTO face_matches (face_id, person_id, score) VALUES (?, ?, ?)",
            (face_id, person_id, score),
        )
        await db.commit()


async def _person_tags(person_id: int | None = None) -> list[dict]:
    """photo_tags(source='person') 행 조회 (person_id 지정 시 필터)."""
    from backend.models.ai_database import _ai_db_path

    async with aiosqlite.connect(_ai_db_path()) as db:
        db.row_factory = aiosqlite.Row
        sql = "SELECT photo_path, tag, person_id FROM photo_tags WHERE source = 'person'"
        params: tuple = ()
        if person_id is not None:
            sql += " AND person_id = ?"
            params = (person_id,)
        async with db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]


# ── 스키마 ────────────────────────────────────────────────────────────


async def test_init_ai_db_creates_person_indexes(client):
    """backend init_ai_db도 워커 DDL과 동일하게 person_id 인덱스를 생성해야 한다."""
    from backend.models.ai_database import _ai_db_path

    async with aiosqlite.connect(_ai_db_path()) as db:
        async with db.execute("SELECT name FROM sqlite_master WHERE type='index'") as cur:
            indexes = {row[0] for row in await cur.fetchall()}
    assert {
        "idx_faces_photo", "idx_face_matches_person", "idx_face_labels_person", "idx_persons_name",
    } <= indexes


async def test_init_ai_db_backfills_person_tags_for_preexisting_labels(client):
    """photo_tags 도입 이전부터 있던 face_labels는 이벤트 동기화를 거친 적이 없으므로,
    init_ai_db()가 1회성으로 소급 채워야 한다(재실행해도 idempotent)."""
    from backend.models.ai_database import _ai_db_path, init_ai_db

    async with aiosqlite.connect(_ai_db_path()) as db:
        cur = await db.execute(
            "INSERT INTO faces (photo_path, bbox, det_score, embedding) VALUES (?, ?, ?, ?)",
            ("2024/legacy.jpg", "[0,0,10,10]", 0.9, b"\x00" * 8),
        )
        face_id = cur.lastrowid
        cur = await db.execute("INSERT INTO persons (name) VALUES ('레거시')")
        person_id = cur.lastrowid
        await db.execute(
            "INSERT INTO face_labels (face_id, person_id) VALUES (?, ?)", (face_id, person_id)
        )
        await db.commit()

    await init_ai_db()
    await init_ai_db()  # 재실행해도 중복 없이 idempotent해야 함

    async with aiosqlite.connect(_ai_db_path()) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT photo_path, tag, person_id FROM photo_tags WHERE source = 'person'"
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
    assert rows == [{"photo_path": "2024/legacy.jpg", "tag": "레거시", "person_id": person_id}]


async def test_init_ai_db_removes_orphaned_person_tags_after_worker_reanalysis(client):
    """워커가 mtime 변경으로 사진을 재분석하면 faces가 DELETE(FK CASCADE로
    face_labels도 함께 삭제)되지만 워커는 photo_tags를 건드리지 않는다 —
    init_ai_db()가 이 반대 방향 불일치도 정리해야 한다."""
    from backend.models.ai_database import _ai_db_path, init_ai_db

    async with aiosqlite.connect(_ai_db_path()) as db:
        cur = await db.execute(
            "INSERT INTO faces (photo_path, bbox, det_score, embedding) VALUES (?, ?, ?, ?)",
            ("2024/reanalyzed.jpg", "[0,0,10,10]", 0.9, b"\x00" * 8),
        )
        face_id = cur.lastrowid
        cur = await db.execute("INSERT INTO persons (name) VALUES ('철수')")
        person_id = cur.lastrowid
        await db.execute(
            "INSERT INTO face_labels (face_id, person_id) VALUES (?, ?)", (face_id, person_id)
        )
        await db.commit()

    await init_ai_db()  # 정상 backfill로 person 태그가 생긴다

    async with aiosqlite.connect(_ai_db_path()) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        # 워커의 재분석 시뮬레이션: faces DELETE → FK CASCADE로 face_labels도 삭제
        await db.execute("DELETE FROM faces WHERE id = ?", (face_id,))
        await db.commit()

    await init_ai_db()

    async with aiosqlite.connect(_ai_db_path()) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM photo_tags WHERE source = 'person'"
        ) as cur:
            assert (await cur.fetchone())[0] == 0


# ── 인물 CRUD ─────────────────────────────────────────────────────────


async def test_people_empty_and_auth_required(admin_client, client):
    r = await admin_client.get("/api/admin/people")
    assert r.status_code == 200 and r.json() == []

    del client.headers["Authorization"]
    r = await client.get("/api/admin/people")
    assert r.status_code in (401, 403)


async def test_create_rename_delete_person(admin_client):
    r = await admin_client.post("/api/admin/people", json={"name": "지우"})
    assert r.status_code == 201
    pid = r.json()["id"]

    # 중복 이름 400
    r = await admin_client.post("/api/admin/people", json={"name": "지우"})
    assert r.status_code == 400
    # 공백 이름 400
    r = await admin_client.post("/api/admin/people", json={"name": "  "})
    assert r.status_code == 400

    r = await admin_client.put(f"/api/admin/people/{pid}", json={"name": "정지우"})
    assert r.status_code == 200 and r.json()["name"] == "정지우"

    # 다른 인물 이름으로 변경 시도 시 중복 400
    pid2 = (await admin_client.post("/api/admin/people", json={"name": "철수"})).json()["id"]
    r = await admin_client.put(f"/api/admin/people/{pid2}", json={"name": "정지우"})
    assert r.status_code == 400
    await admin_client.delete(f"/api/admin/people/{pid2}")

    r = await admin_client.delete(f"/api/admin/people/{pid}")
    assert r.status_code == 204
    r = await admin_client.delete(f"/api/admin/people/{pid}")
    assert r.status_code == 404


async def test_get_person(admin_client, client):
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]

    r = await admin_client.get(f"/api/admin/people/{pid}")
    assert r.status_code == 200
    body = r.json()
    assert body["id"] == pid and body["name"] == "지우"
    assert body["labeled_count"] == 0 and body["matched_count"] == 0

    r = await admin_client.get("/api/admin/people/999")
    assert r.status_code == 404

    del client.headers["Authorization"]
    r = await client.get(f"/api/admin/people/{pid}")
    assert r.status_code in (401, 403)


# ── 인물 커버 ─────────────────────────────────────────────────────────


async def test_person_cover_defaults_to_earliest_labeled(admin_client):
    face_ids = await _seed_faces(2)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})
    await admin_client.post(f"/api/admin/faces/{face_ids[1]}/label", json={"person_id": pid})

    r = await admin_client.get(f"/api/admin/people/{pid}")
    assert r.json()["cover_face_id"] == face_ids[0]  # 먼저 확정된 얼굴


async def test_person_cover_set_and_reset(admin_client):
    face_ids = await _seed_faces(2)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})
    await admin_client.post(f"/api/admin/faces/{face_ids[1]}/label", json={"person_id": pid})

    r = await admin_client.put(f"/api/admin/people/{pid}/cover", json={"face_id": face_ids[1]})
    assert r.status_code == 200
    assert r.json() == {"id": pid, "cover_face_id": face_ids[1]}

    r = await admin_client.get(f"/api/admin/people/{pid}")
    assert r.json()["cover_face_id"] == face_ids[1]

    # list_people도 동일하게 반영돼야 한다
    r = await admin_client.get("/api/admin/people")
    assert next(p for p in r.json() if p["id"] == pid)["cover_face_id"] == face_ids[1]

    # None으로 되돌리면 자동(가장 먼저 확정된 얼굴)으로 복귀
    r = await admin_client.put(f"/api/admin/people/{pid}/cover", json={"face_id": None})
    assert r.status_code == 200
    r = await admin_client.get(f"/api/admin/people/{pid}")
    assert r.json()["cover_face_id"] == face_ids[0]


async def test_person_cover_rejects_face_not_labeled_to_person(admin_client):
    face_ids = await _seed_faces(2)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    other_pid = (await admin_client.post("/api/admin/people", json={"name": "철수"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": other_pid})

    r = await admin_client.put(f"/api/admin/people/{pid}/cover", json={"face_id": face_ids[0]})
    assert r.status_code == 400


async def test_person_cover_404_unknown_person(admin_client):
    r = await admin_client.put("/api/admin/people/9999/cover", json={"face_id": 1})
    assert r.status_code == 404


async def test_person_cover_requires_auth(client):
    r = await client.put("/api/admin/people/1/cover", json={"face_id": 1})
    assert r.status_code in (401, 403)


async def test_person_cover_falls_back_when_unlabeled(admin_client):
    """명시적으로 지정한 커버 얼굴의 라벨이 해제되면(재라벨 포함) 자동으로
    폴백해야 한다 — cover_face_id는 FK 없이 조회 시점에만 유효성을 검사한다."""
    face_ids = await _seed_faces(2)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})
    await admin_client.post(f"/api/admin/faces/{face_ids[1]}/label", json={"person_id": pid})
    await admin_client.put(f"/api/admin/people/{pid}/cover", json={"face_id": face_ids[1]})

    r = await admin_client.delete(f"/api/admin/faces/{face_ids[1]}/label")
    assert r.status_code == 204

    r = await admin_client.get(f"/api/admin/people/{pid}")
    assert r.json()["cover_face_id"] == face_ids[0]  # 남은 얼굴로 자동 폴백


# ── 얼굴 라벨/조회 ────────────────────────────────────────────────────


async def test_label_and_person_faces(admin_client):
    face_ids = await _seed_faces(3)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await _seed_match(face_ids[1], pid, 0.7)   # 자동 매칭 얼굴
    await _seed_match(face_ids[2], pid, 0.6)   # 매칭됐지만 아래에서 '아님' 교정

    # 라벨 확정 + 무시 교정
    r = await admin_client.post(
        f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid}
    )
    assert r.status_code == 200
    r = await admin_client.post(
        f"/api/admin/faces/{face_ids[2]}/label", json={"person_id": None}
    )
    assert r.status_code == 200

    r = await admin_client.get(f"/api/admin/people/{pid}/faces")
    faces = r.json()["faces"]
    # 라벨 1 + 매칭 1 (무시 교정된 face2는 제외)
    assert [(f["face_id"], f["source"]) for f in faces] == [
        (face_ids[0], "labeled"), (face_ids[1], "matched"),
    ]

    r = await admin_client.get(f"/api/admin/people/{pid}/faces?source=labeled")
    assert len(r.json()["faces"]) == 1

    # 인물 목록 카운트 반영
    people = (await admin_client.get("/api/admin/people")).json()
    assert people[0]["labeled_count"] == 1 and people[0]["matched_count"] == 1

    # 사진 목록 (라벨+매칭 사진, 중복 제거)
    photos = (await admin_client.get(f"/api/admin/people/{pid}/photos")).json()["photos"]
    assert photos == ["2024/photo_0.jpg", "2024/photo_1.jpg"]

    # source=labeled — 확정 사진만 (매칭된 photo_1.jpg 제외)
    photos = (await admin_client.get(f"/api/admin/people/{pid}/photos?source=labeled")).json()["photos"]
    assert photos == ["2024/photo_0.jpg"]

    # 잘못된 source 422
    r = await admin_client.get(f"/api/admin/people/{pid}/photos?source=bogus")
    assert r.status_code == 422


async def test_person_faces_max_score_and_offset(admin_client):
    """max_score — 임계값 미리보기용 필터, offset/limit — 더보기 페이지네이션."""
    face_ids = await _seed_faces(3)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await _seed_match(face_ids[0], pid, 0.9)
    await _seed_match(face_ids[1], pid, 0.7)
    await _seed_match(face_ids[2], pid, 0.5)

    r = await admin_client.get(f"/api/admin/people/{pid}/faces?source=matched&max_score=0.7")
    assert r.status_code == 200
    faces = r.json()["faces"]
    assert [f["face_id"] for f in faces] == [face_ids[1], face_ids[2]]

    # 경계값 포함 여부: max_score와 정확히 같은 점수도 포함(<=)
    r = await admin_client.get(f"/api/admin/people/{pid}/faces?source=matched&max_score=0.9")
    faces = r.json()["faces"]
    assert [f["face_id"] for f in faces] == [face_ids[0], face_ids[1], face_ids[2]]

    r = await admin_client.get(f"/api/admin/people/{pid}/faces?source=matched&limit=1&offset=1")
    faces = r.json()["faces"]
    assert [f["face_id"] for f in faces] == [face_ids[1]]

    r = await admin_client.get(f"/api/admin/people/{pid}/faces?source=matched&max_score=1.5")
    assert r.status_code == 422


async def _seed_labeled_faces(person_id: int, paths_mtimes: list[tuple[str, float | None]]) -> list[int]:
    """경로·mtime을 지정해 얼굴 삽입 + 확정 라벨. mtime=None이면 photos_analyzed 행 생략."""
    from backend.models.ai_database import _ai_db_path

    ids = []
    async with aiosqlite.connect(_ai_db_path()) as db:
        for path, mtime in paths_mtimes:
            cur = await db.execute(
                "INSERT INTO faces (photo_path, bbox, det_score, embedding) VALUES (?, ?, ?, ?)",
                (path, "[0,0,10,10]", 0.9, b"\x00" * 8),
            )
            ids.append(cur.lastrowid)
            await db.execute(
                "INSERT INTO face_labels (face_id, person_id) VALUES (?, ?)", (cur.lastrowid, person_id)
            )
            if mtime is not None:
                await db.execute(
                    "INSERT OR IGNORE INTO photos_analyzed (path, mtime) VALUES (?, ?)", (path, mtime)
                )
        await db.commit()
    return ids


async def test_labeled_faces_sort(admin_client):
    """확정 얼굴 정렬 — 기본은 최근 추가순(face id 내림차순)."""
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    ids = await _seed_labeled_faces(pid, [
        ("b/2.jpg", 300.0), ("a/1.jpg", 100.0), ("c/3.jpg", None),
    ])
    url = f"/api/admin/people/{pid}/faces?source=labeled"

    async def order(sort: str | None = None) -> list[int]:
        r = await admin_client.get(url + (f"&sort={sort}" if sort else ""))
        assert r.status_code == 200
        return [f["face_id"] for f in r.json()["faces"]]

    assert await order() == [ids[2], ids[1], ids[0]]
    assert await order("added_desc") == [ids[2], ids[1], ids[0]]
    assert await order("added_asc") == ids
    # mtime 없는 얼굴(photos_analyzed 행 없음)은 방향과 무관하게 끝으로
    assert await order("mtime_desc") == [ids[0], ids[1], ids[2]]
    assert await order("mtime_asc") == [ids[1], ids[0], ids[2]]
    assert await order("path_asc") == [ids[1], ids[0], ids[2]]
    assert len(await order("labeled_desc")) == 3

    # 페이지네이션은 정렬 후 적용
    r = await admin_client.get(url + "&sort=added_asc&limit=1&offset=1")
    assert [f["face_id"] for f in r.json()["faces"]] == [ids[1]]

    # 허용되지 않은 sort 값 422 (ORDER BY 화이트리스트)
    r = await admin_client.get(url + "&sort=f.id;DROP")
    assert r.status_code == 422


async def test_labeled_faces_search(admin_client):
    """q — 사진 경로(폴더+파일명) 부분일치 필터, LIKE 와일드카드는 리터럴 취급."""
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    ids = await _seed_labeled_faces(pid, [
        ("2024/제주여행/IMG_001.jpg", 1.0), ("2024/서울/IMG001.jpg", 2.0), ("2023/제주/DSC.jpg", 3.0),
    ])
    url = f"/api/admin/people/{pid}/faces"

    async def search(q: str) -> list[int]:
        r = await admin_client.get(url, params={"source": "labeled", "q": q})
        assert r.status_code == 200
        return [f["face_id"] for f in r.json()["faces"]]

    assert await search("제주") == [ids[2], ids[0]]         # 폴더명 매칭
    assert await search("img_") == [ids[0]]                # 파일명, 대소문자 무시, '_' 리터럴
    assert await search("%") == []                         # '%' 리터럴
    assert await search("2024/서울") == [ids[1]]            # 경로 구분자 포함
    assert await search("  ") == [ids[2], ids[1], ids[0]]  # 공백만이면 필터 없음

    # 다른 인물의 같은 경로 얼굴은 섞이지 않음
    other = (await admin_client.post("/api/admin/people", json={"name": "민수"})).json()["id"]
    await _seed_labeled_faces(other, [("2024/제주여행/other.jpg", 4.0)])
    assert await search("제주") == [ids[2], ids[0]]

    # matched에도 같은 필터 적용
    face = (await _seed_faces(1))[0]  # 2024/photo_0.jpg
    await _seed_match(face, pid, 0.8)
    r = await admin_client.get(f"/api/admin/people/{pid}/faces", params={"source": "matched", "q": "photo"})
    assert [f["face_id"] for f in r.json()["faces"]] == [face]
    r = await admin_client.get(f"/api/admin/people/{pid}/faces", params={"source": "all", "q": "제주"})
    assert {f["face_id"] for f in r.json()["faces"]} == {ids[0], ids[2]}


async def test_person_photos_detail(admin_client):
    """슬라이드쇼용 상세 사진 목록 — URL 구성, 무시 교정 제외, 페이지네이션."""
    face_ids = await _seed_faces(3)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})
    await _seed_match(face_ids[1], pid, 0.7)
    await _seed_match(face_ids[2], pid, 0.6)
    await admin_client.post(f"/api/admin/faces/{face_ids[2]}/label", json={"person_id": None})

    r = await admin_client.get(f"/api/admin/people/{pid}/photos-detail")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 2 and len(body["photos"]) == 2
    p0 = body["photos"][0]
    assert p0["url"] == "/api/admin/photo?path=2024/photo_0.jpg"
    assert p0["thumb_small_url"] == "/api/admin/thumb?path=2024/photo_0.jpg&size=small"
    assert p0["thumb_medium_url"] == "/api/admin/thumb?path=2024/photo_0.jpg&size=medium"
    assert p0["thumb_large_url"] == "/api/admin/thumb?path=2024/photo_0.jpg&size=large"
    assert p0["filename"] == "photo_0.jpg"

    # 페이지네이션: page=2&size=1 → 두 번째 사진만
    r = await admin_client.get(f"/api/admin/people/{pid}/photos-detail?page=2&size=1")
    body = r.json()
    assert body["total"] == 2 and body["page"] == 2
    assert [p["filename"] for p in body["photos"]] == ["photo_1.jpg"]

    # size=0은 비허용 (전체 EXIF 일괄 읽기 방지)
    r = await admin_client.get(f"/api/admin/people/{pid}/photos-detail?size=0")
    assert r.status_code == 422

    # 범위 밖 페이지는 빈 목록 (total은 유지)
    r = await admin_client.get(f"/api/admin/people/{pid}/photos-detail?page=9&size=1")
    body = r.json()
    assert body["total"] == 2 and body["photos"] == []

    # 없는 인물 404
    r = await admin_client.get("/api/admin/people/999/photos-detail")
    assert r.status_code == 404


async def test_person_photos_detail_includes_all_source_tags(admin_client):
    """정보 패널(i 버튼) 노출용 — Admin 응답은 person/location/ai/path/manual
    5개 source 전부 채워져야 한다(doc/tagging_requirement.md 노출 범위 표)."""
    import aiosqlite

    from backend.models.ai_database import _ai_db_path

    face_ids = await _seed_faces(1)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})

    async with aiosqlite.connect(_ai_db_path()) as db:
        await db.execute(
            "INSERT INTO photo_tags (photo_path, tag, source) VALUES "
            "('2024/photo_0.jpg', '서울', 'location'), "
            "('2024/photo_0.jpg', '대한민국', 'location'), "
            "('2024/photo_0.jpg', '캠핑', 'ai'), "
            "('2024/photo_0.jpg', '서울대공원', 'path'), "
            "('2024/photo_0.jpg', '눈사람', 'manual')"
        )
        await db.commit()

    r = await admin_client.get(f"/api/admin/people/{pid}/photos-detail")
    photo = r.json()["photos"][0]
    assert photo["person_tags"] == ["지우"]
    assert photo["location_tags"] == ["서울", "대한민국"]  # city 먼저(삽입 순서), 알파벳순 아님
    assert photo["ai_tags"] == ["캠핑"]
    assert photo["path_tags"] == ["서울대공원"]
    assert photo["manual_tags"] == ["눈사람"]


async def test_person_photos_detail_excludes_disabled_category_tags(admin_client):
    """위치 인식을 끄면 DB에 남아있는 location 태그도 응답에서 제외돼야 한다."""
    from backend.models.ai_database import _ai_db_path

    face_ids = await _seed_faces(1)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})

    async with aiosqlite.connect(_ai_db_path()) as db:
        await db.execute(
            "INSERT INTO photo_tags (photo_path, tag, source) VALUES "
            "('2024/photo_0.jpg', '서울', 'location'), "
            "('2024/photo_0.jpg', '캠핑', 'ai')"
        )
        await db.commit()

    await admin_client.patch("/api/admin/ai/settings", json={"location_enabled": False})
    r = await admin_client.get(f"/api/admin/people/{pid}/photos-detail")
    photo = r.json()["photos"][0]
    assert photo["location_tags"] == []
    assert photo["ai_tags"] == ["캠핑"]


async def test_person_photos_detail_source_labeled(admin_client):
    """source=labeled — 확정(라벨) 얼굴 사진만, 추정 매칭 제외. file_path 포함."""
    face_ids = await _seed_faces(3)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})
    await _seed_match(face_ids[1], pid, 0.7)   # 추정 매칭 — labeled에서 제외
    await _seed_match(face_ids[2], pid, 0.6)
    await admin_client.post(f"/api/admin/faces/{face_ids[2]}/label", json={"person_id": None})

    r = await admin_client.get(f"/api/admin/people/{pid}/photos-detail?source=labeled")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 1
    assert [p["filename"] for p in body["photos"]] == ["photo_0.jpg"]
    assert body["photos"][0]["file_path"] == "2024/photo_0.jpg"

    # 기본(all)은 확정+추정 모두
    r = await admin_client.get(f"/api/admin/people/{pid}/photos-detail")
    assert r.json()["total"] == 2

    # 잘못된 source 422
    r = await admin_client.get(f"/api/admin/people/{pid}/photos-detail?source=bogus")
    assert r.status_code == 422


async def test_person_photos_detail_auth_required(client):
    r = await client.get("/api/admin/people/1/photos-detail")
    assert r.status_code in (401, 403)


async def test_person_photos_detail_snapshot_freezes_pagination(admin_client):
    """slideshow 재생 중 다른 얼굴이 라벨링돼도 이미 발급된 snapshot의 페이지 구성은
    바뀌지 않아야 한다 (OFFSET 재계산 시 페이지가 밀리는 문제 방지)."""
    face_ids = await _seed_faces(3)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})
    await admin_client.post(f"/api/admin/faces/{face_ids[2]}/label", json={"person_id": pid})

    r1 = await admin_client.get(f"/api/admin/people/{pid}/photos-detail?source=labeled&page=1&size=1")
    body1 = r1.json()
    assert body1["total"] == 2
    assert [p["filename"] for p in body1["photos"]] == ["photo_0.jpg"]
    snapshot = body1["snapshot"]
    assert snapshot

    # 재생 도중 photo_1이 같은 인물로 라벨링됨 — 사전순으로 목록 중간에 끼어든다
    await admin_client.post(f"/api/admin/faces/{face_ids[1]}/label", json={"person_id": pid})

    # 같은 snapshot으로 이어서 요청하면 최초 계산 당시 목록(2장)이 그대로 유지되어야 함
    r2 = await admin_client.get(
        f"/api/admin/people/{pid}/photos-detail?source=labeled&page=2&size=1&snapshot={snapshot}"
    )
    body2 = r2.json()
    assert body2["total"] == 2
    assert [p["filename"] for p in body2["photos"]] == ["photo_2.jpg"]
    assert body2["snapshot"] == snapshot

    # snapshot 없이 새로 요청하면 갱신된 3장 기준으로 다시 계산된다
    r3 = await admin_client.get(f"/api/admin/people/{pid}/photos-detail?source=labeled&page=2&size=1")
    body3 = r3.json()
    assert body3["total"] == 3
    assert [p["filename"] for p in body3["photos"]] == ["photo_1.jpg"]


async def test_person_photos_detail_snapshot_scoped_to_person_and_source(admin_client):
    """다른 인물/source에서 발급된 snapshot 토큰을 재사용하면 무시하고 새로 계산해야
    한다 — 토큰이 자신이 속한 (person_id, source) 조합에서만 유효해야 함."""
    face_ids = await _seed_faces(2)
    pid_a = (await admin_client.post("/api/admin/people", json={"name": "인물A"})).json()["id"]
    pid_b = (await admin_client.post("/api/admin/people", json={"name": "인물B"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid_a})
    await admin_client.post(f"/api/admin/faces/{face_ids[1]}/label", json={"person_id": pid_b})

    r_a = await admin_client.get(f"/api/admin/people/{pid_a}/photos-detail?source=labeled")
    snapshot_a = r_a.json()["snapshot"]

    # 인물 A의 snapshot을 인물 B 조회에 재사용해도 인물 B 자신의 목록으로 계산돼야 함
    r_b = await admin_client.get(
        f"/api/admin/people/{pid_b}/photos-detail?source=labeled&snapshot={snapshot_a}"
    )
    body_b = r_b.json()
    assert body_b["total"] == 1
    assert body_b["photos"][0]["filename"] == "photo_1.jpg"
    assert body_b["snapshot"] != snapshot_a


async def test_person_photos_detail_unknown_snapshot_recomputes(admin_client):
    """모르는(만료·재시작된) snapshot 토큰이 오면 에러 없이 새로 계산해 새 토큰을 발급한다."""
    face_ids = await _seed_faces(1)
    pid = (await admin_client.post("/api/admin/people", json={"name": "철수"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})

    r = await admin_client.get(
        f"/api/admin/people/{pid}/photos-detail?source=labeled&snapshot=doesnotexist"
    )
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 1
    assert body["snapshot"] and body["snapshot"] != "doesnotexist"


async def test_person_slideshow_meta(admin_client):
    """인물 슬라이드쇼 loadAlbum용 메타 — 앨범이 없으므로 전역 설정 폴백, 음악은 항상 없음."""
    pid = (await admin_client.post("/api/admin/people", json={"name": "민수"})).json()["id"]

    r = await admin_client.get(f"/api/admin/people/{pid}/slideshow-meta")
    assert r.status_code == 200
    body = r.json()
    assert body["music_count"] == 0
    assert body["music_names"] == []
    defaults = body["slideshow_defaults"]
    assert defaults["music"] is False
    assert defaults["interval"] == 5
    assert defaults["order"] == "sequential"
    assert defaults["loop"] is True

    # 전역 설정 변경이 그대로 반영되는지 확인
    await admin_client.patch("/api/admin/settings", json={"slideshow_interval": 15})
    r2 = await admin_client.get(f"/api/admin/people/{pid}/slideshow-meta")
    assert r2.json()["slideshow_defaults"]["interval"] == 15

    r3 = await admin_client.get("/api/admin/people/999/slideshow-meta")
    assert r3.status_code == 404


async def test_person_slideshow_meta_auth_required(client):
    r = await client.get("/api/admin/people/1/slideshow-meta")
    assert r.status_code in (401, 403)


async def test_label_validation(admin_client):
    r = await admin_client.post("/api/admin/faces/999/label", json={"person_id": None})
    assert r.status_code == 404  # 없는 얼굴

    face_ids = await _seed_faces(1)
    r = await admin_client.post(
        f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": 999}
    )
    assert r.status_code == 404  # 없는 인물


async def test_similar_faces(admin_client):
    ids = await _seed_faces_with_embeddings([
        [1.0, 0.0, 0.0],   # 기준
        [0.9, 0.1, 0.0],   # 기준과 가까움
        [0.0, 1.0, 0.0],   # 기준과 직교(안 비슷함)
    ])

    r = await admin_client.get(f"/api/admin/faces/{ids[0]}/similar")
    assert r.status_code == 200
    faces = r.json()["faces"]
    # 기준 얼굴 자신(유사도 1.0)이 최상단, 그다음 가까운 순
    assert [f["face_id"] for f in faces] == [ids[0], ids[1], ids[2]]
    assert faces[0]["score"] == 1.0
    assert faces[1]["score"] > faces[2]["score"]

    # 없는 얼굴 404
    r = await admin_client.get("/api/admin/faces/999/similar")
    assert r.status_code == 404

    # 이미 라벨된 얼굴은 결과에서 제외 (기준 얼굴 자신은 라벨 여부와 무관하게 포함)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{ids[1]}/label", json={"person_id": pid})
    r = await admin_client.get(f"/api/admin/faces/{ids[0]}/similar")
    assert [f["face_id"] for f in r.json()["faces"]] == [ids[0], ids[2]]


async def test_similar_faces_candidate_limit_still_includes_seed(admin_client, monkeypatch):
    """SIMILAR_FACES_CANDIDATE_LIMIT로 후보가 잘려도 기준 얼굴 자신은 결과에 포함되어야 함."""
    import backend.routers.admin_people as admin_people

    monkeypatch.setattr(admin_people, "_SIMILAR_FACES_CANDIDATE_LIMIT", 1)

    ids = await _seed_faces_with_embeddings([
        [1.0, 0.0, 0.0],   # 기준 (가장 오래된 id → LIMIT 1 + id DESC 정렬에서 밀림)
        [0.0, 1.0, 0.0],
        [0.0, 0.0, 1.0],   # 가장 최신 id → LIMIT 1로 유일하게 선택될 후보
    ])

    r = await admin_client.get(f"/api/admin/faces/{ids[0]}/similar")
    assert r.status_code == 200
    face_ids = [f["face_id"] for f in r.json()["faces"]]
    assert ids[0] in face_ids  # LIMIT에 밀려도 기준 얼굴은 항상 포함
    assert r.json()["faces"][0]["face_id"] == ids[0]
    assert r.json()["faces"][0]["score"] == 1.0


async def test_unassigned_faces(admin_client):
    face_ids = await _seed_faces(2)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await _seed_match(face_ids[0], pid)

    r = await admin_client.get("/api/admin/faces/unassigned")
    faces = r.json()["faces"]
    assert [f["face_id"] for f in faces] == [face_ids[1]]


async def test_ignored_faces(admin_client, client):
    face_ids = await _seed_faces(3)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]

    # face0·face1 무시, face2는 인물 라벨
    r = await admin_client.post(
        "/api/admin/faces/batch-label", json={"face_ids": face_ids[:2], "person_id": None}
    )
    assert r.status_code == 200
    await admin_client.post(f"/api/admin/faces/{face_ids[2]}/label", json={"person_id": pid})

    r = await admin_client.get("/api/admin/faces/ignored")
    assert r.status_code == 200
    faces = r.json()["faces"]
    assert {f["face_id"] for f in faces} == {face_ids[0], face_ids[1]}
    assert all(f["labeled_at"] is not None for f in faces)

    # 페이지네이션
    r = await admin_client.get("/api/admin/faces/ignored?limit=1&offset=1")
    assert len(r.json()["faces"]) == 1

    # 무시 해제(라벨 삭제) 후 목록에서 빠짐 + 미분류로 복귀
    r = await admin_client.delete(f"/api/admin/faces/{face_ids[0]}/label")
    assert r.status_code == 204
    faces = (await admin_client.get("/api/admin/faces/ignored")).json()["faces"]
    assert [f["face_id"] for f in faces] == [face_ids[1]]
    unassigned = (await admin_client.get("/api/admin/faces/unassigned")).json()["faces"]
    assert face_ids[0] in {f["face_id"] for f in unassigned}

    # 무시된 얼굴을 인물로 재지정하면 목록에서 빠짐
    r = await admin_client.post(
        "/api/admin/faces/batch-label", json={"face_ids": [face_ids[1]], "person_id": pid}
    )
    assert r.status_code == 200
    assert (await admin_client.get("/api/admin/faces/ignored")).json()["faces"] == []

    # 인증 필요
    del client.headers["Authorization"]
    r = await client.get("/api/admin/faces/ignored")
    assert r.status_code in (401, 403)


async def test_batch_label_faces(admin_client):
    face_ids = await _seed_faces(3)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]

    r = await admin_client.post(
        "/api/admin/faces/batch-label",
        json={"face_ids": face_ids[:2], "person_id": pid},
    )
    assert r.status_code == 200 and r.json() == {"count": 2}

    faces = (await admin_client.get(f"/api/admin/people/{pid}/faces?source=labeled")).json()["faces"]
    assert {f["face_id"] for f in faces} == {face_ids[0], face_ids[1]}

    # 빈 목록 400
    r = await admin_client.post("/api/admin/faces/batch-label", json={"face_ids": []})
    assert r.status_code == 400

    # 없는 인물 404
    r = await admin_client.post(
        "/api/admin/faces/batch-label", json={"face_ids": [face_ids[2]], "person_id": 999}
    )
    assert r.status_code == 404

    # 없는 얼굴 포함 시 404 (전체 롤백 — 존재하는 얼굴도 라벨 안 됨)
    r = await admin_client.post(
        "/api/admin/faces/batch-label", json={"face_ids": [face_ids[2], 999], "person_id": pid}
    )
    assert r.status_code == 404
    faces = (await admin_client.get(f"/api/admin/people/{pid}/faces?source=labeled")).json()["faces"]
    assert face_ids[2] not in {f["face_id"] for f in faces}

    # face_ids 5000개 초과 시 422
    r = await admin_client.post(
        "/api/admin/faces/batch-label",
        json={"face_ids": list(range(5001)), "person_id": pid},
    )
    assert r.status_code == 422


async def test_batch_unlabel_faces(admin_client, client):
    face_ids = await _seed_faces(3)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(
        "/api/admin/faces/batch-label", json={"face_ids": face_ids, "person_id": pid}
    )

    # face_ids 5000개 초과 시 422
    r = await admin_client.post(
        "/api/admin/faces/batch-unlabel", json={"face_ids": list(range(5001))}
    )
    assert r.status_code == 422

    # 두 개만 한 번에 라벨 삭제
    r = await admin_client.post(
        "/api/admin/faces/batch-unlabel", json={"face_ids": face_ids[:2]}
    )
    assert r.status_code == 204

    faces = (await admin_client.get(f"/api/admin/people/{pid}/faces?source=labeled")).json()["faces"]
    assert {f["face_id"] for f in faces} == {face_ids[2]}

    # 빈 목록 400
    r = await admin_client.post(
        "/api/admin/faces/batch-unlabel", json={"face_ids": []}
    )
    assert r.status_code == 400

    # 존재하지 않는 face_id가 섞여도 존재하는 것만 조용히 삭제
    r = await admin_client.post(
        "/api/admin/faces/batch-unlabel", json={"face_ids": [face_ids[2], 999]}
    )
    assert r.status_code == 204
    faces = (await admin_client.get(f"/api/admin/people/{pid}/faces?source=labeled")).json()["faces"]
    assert faces == []

    # 인증 필요
    del client.headers["Authorization"]
    r = await client.post(
        "/api/admin/faces/batch-unlabel", json={"face_ids": face_ids[:1]}
    )
    assert r.status_code in (401, 403)


async def test_unlabel_person_photo(admin_client, client):
    """사진 경로 기준 라벨 일괄 해제 — 전체 사진 라이트박스 '확정 해제' 버튼용."""
    face_ids = await _seed_faces(3)  # photo_0/1/2.jpg 각 1개 얼굴
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})
    await admin_client.post(f"/api/admin/faces/{face_ids[1]}/label", json={"person_id": pid})

    r = await admin_client.delete(
        f"/api/admin/people/{pid}/photo-label", params={"path": "2024/photo_0.jpg"}
    )
    assert r.status_code == 204

    faces = (await admin_client.get(f"/api/admin/people/{pid}/faces?source=labeled")).json()["faces"]
    assert {f["face_id"] for f in faces} == {face_ids[1]}

    # path 쿼리 파라미터 누락 422
    r = await admin_client.delete(f"/api/admin/people/{pid}/photo-label")
    assert r.status_code == 422

    # 해당 사진에 라벨이 없어도(이미 해제됐거나 원래 없음) 조용히 204
    r = await admin_client.delete(
        f"/api/admin/people/{pid}/photo-label", params={"path": "2024/photo_0.jpg"}
    )
    assert r.status_code == 204

    # 없는 인물 404
    r = await admin_client.delete(
        "/api/admin/people/999/photo-label", params={"path": "2024/photo_0.jpg"}
    )
    assert r.status_code == 404

    # 인증 필요
    del client.headers["Authorization"]
    r = await client.delete(
        f"/api/admin/people/{pid}/photo-label", params={"path": "2024/photo_1.jpg"}
    )
    assert r.status_code in (401, 403)


async def test_confirm_matched_by_score(admin_client):
    face_ids = await _seed_faces(3)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await _seed_match(face_ids[0], pid, 0.8)
    await _seed_match(face_ids[1], pid, 0.6)
    await _seed_match(face_ids[2], pid, 0.5)

    r = await admin_client.post(
        f"/api/admin/people/{pid}/confirm-matched", json={"min_score": 0.7}
    )
    assert r.status_code == 200 and r.json() == {"count": 1}

    faces = (await admin_client.get(f"/api/admin/people/{pid}/faces?source=labeled")).json()["faces"]
    assert [f["face_id"] for f in faces] == [face_ids[0]]

    matched = (await admin_client.get(f"/api/admin/people/{pid}/faces?source=matched")).json()["faces"]
    assert {f["face_id"] for f in matched} == {face_ids[1], face_ids[2]}

    # 이미 확정된 얼굴은 재확정 대상에서 자동 제외 (count 0)
    r = await admin_client.post(
        f"/api/admin/people/{pid}/confirm-matched", json={"min_score": 0.7}
    )
    assert r.json() == {"count": 0}

    # 없는 인물 404
    r = await admin_client.post(
        "/api/admin/people/999/confirm-matched", json={"min_score": 0.5}
    )
    assert r.status_code == 404

    # 범위 밖 min_score 422
    r = await admin_client.post(
        f"/api/admin/people/{pid}/confirm-matched", json={"min_score": 1.5}
    )
    assert r.status_code == 422


async def test_delete_label_undo(admin_client):
    face_ids = await _seed_faces(1)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})

    r = await admin_client.delete(f"/api/admin/faces/{face_ids[0]}/label")
    assert r.status_code == 204
    faces = (await admin_client.get(f"/api/admin/people/{pid}/faces")).json()["faces"]
    assert faces == []


# ── photo_tags(source='person') 동기화 ──────────────────────────────


async def test_set_face_label_syncs_person_tag(admin_client):
    face_ids = await _seed_faces(1)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]

    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})
    tags = await _person_tags(pid)
    assert tags == [{"photo_path": "2024/photo_0.jpg", "tag": "지우", "person_id": pid}]

    # 다른 인물로 재라벨 — 이전 인물 태그는 사라지고 새 인물 태그가 붙는다
    pid2 = (await admin_client.post("/api/admin/people", json={"name": "철수"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid2})
    assert await _person_tags(pid) == []
    assert await _person_tags(pid2) == [
        {"photo_path": "2024/photo_0.jpg", "tag": "철수", "person_id": pid2}
    ]

    # 무시(person_id=null) 처리 시 태그도 제거
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": None})
    assert await _person_tags(pid2) == []


async def test_face_label_keeps_tag_while_other_face_same_person_same_photo_remains(admin_client):
    """같은 사진에 같은 인물의 얼굴이 2개 있을 때, 하나만 라벨 변경/해제해도
    다른 얼굴이 그 인물을 가리키는 동안은 태그가 유지돼야 한다."""
    from backend.models.ai_database import _ai_db_path

    async with aiosqlite.connect(_ai_db_path()) as db:
        ids = []
        for _ in range(2):
            cur = await db.execute(
                "INSERT INTO faces (photo_path, bbox, det_score, embedding) VALUES (?, ?, ?, ?)",
                ("2024/group.jpg", "[0,0,10,10]", 0.9, b"\x00" * 8),
            )
            ids.append(cur.lastrowid)
        await db.commit()
    face_a, face_b = ids

    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_a}/label", json={"person_id": pid})
    await admin_client.post(f"/api/admin/faces/{face_b}/label", json={"person_id": pid})
    assert await _person_tags(pid) == [
        {"photo_path": "2024/group.jpg", "tag": "지우", "person_id": pid}
    ]

    # face_a 라벨만 해제 — face_b가 아직 이 인물을 가리키므로 태그는 유지
    r = await admin_client.delete(f"/api/admin/faces/{face_a}/label")
    assert r.status_code == 204
    assert await _person_tags(pid) == [
        {"photo_path": "2024/group.jpg", "tag": "지우", "person_id": pid}
    ]

    # 마지막 남은 face_b도 해제 — 그제서야 태그 제거
    r = await admin_client.delete(f"/api/admin/faces/{face_b}/label")
    assert r.status_code == 204
    assert await _person_tags(pid) == []


async def test_batch_label_and_unlabel_sync_person_tags(admin_client):
    face_ids = await _seed_faces(3)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]

    await admin_client.post(
        "/api/admin/faces/batch-label", json={"face_ids": face_ids, "person_id": pid}
    )
    assert {t["photo_path"] for t in await _person_tags(pid)} == {
        "2024/photo_0.jpg", "2024/photo_1.jpg", "2024/photo_2.jpg",
    }

    # 재배치: 두 얼굴만 다른 인물로 이동
    pid2 = (await admin_client.post("/api/admin/people", json={"name": "철수"})).json()["id"]
    await admin_client.post(
        "/api/admin/faces/batch-label", json={"face_ids": face_ids[:2], "person_id": pid2}
    )
    assert {t["photo_path"] for t in await _person_tags(pid)} == {"2024/photo_2.jpg"}
    assert {t["photo_path"] for t in await _person_tags(pid2)} == {
        "2024/photo_0.jpg", "2024/photo_1.jpg",
    }

    # 일괄 라벨 해제
    await admin_client.post(
        "/api/admin/faces/batch-unlabel", json={"face_ids": face_ids}
    )
    assert await _person_tags(pid) == []
    assert await _person_tags(pid2) == []


async def test_unlabel_person_photo_syncs_tag(admin_client):
    face_ids = await _seed_faces(1)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})
    assert await _person_tags(pid) != []

    await admin_client.delete(
        f"/api/admin/people/{pid}/photo-label", params={"path": "2024/photo_0.jpg"}
    )
    assert await _person_tags(pid) == []


async def test_confirm_matched_by_score_syncs_tag(admin_client):
    face_ids = await _seed_faces(2)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await _seed_match(face_ids[0], pid, 0.9)
    await _seed_match(face_ids[1], pid, 0.5)

    await admin_client.post(
        f"/api/admin/people/{pid}/confirm-matched", json={"min_score": 0.8}
    )
    assert await _person_tags(pid) == [
        {"photo_path": "2024/photo_0.jpg", "tag": "지우", "person_id": pid}
    ]


async def test_rename_person_updates_photo_tags(admin_client):
    face_ids = await _seed_faces(1)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})

    await admin_client.put(f"/api/admin/people/{pid}", json={"name": "정지우"})
    tags = await _person_tags(pid)
    assert tags == [{"photo_path": "2024/photo_0.jpg", "tag": "정지우", "person_id": pid}]


async def test_rename_person_clears_stale_conflicting_tag_from_deleted_person(admin_client):
    """persons.name의 전역 UNIQUE는 '살아있는' 인물끼리만 보장한다 — 재시작(init_ai_db)
    전이라 photo_tags에는 이미 삭제된 인물(person_id=9999, persons row 없음)의 동명
    태그가 같은 사진에 남아있을 수 있다. 이 경우에도 rename이 UNIQUE(photo_path, tag,
    source) 충돌 없이 성공하고 태그가 새 이름으로 옮겨가야 한다."""
    from backend.models.ai_database import _ai_db_path

    face_ids = await _seed_faces(1)
    photo_path = "2024/photo_0.jpg"
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})

    async with aiosqlite.connect(_ai_db_path()) as db:
        await db.execute(
            """INSERT INTO photo_tags (photo_path, tag, source, person_id)
               VALUES (?, '철수', 'person', 9999)""",
            (photo_path,),
        )
        await db.commit()

    r = await admin_client.put(f"/api/admin/people/{pid}", json={"name": "철수"})
    assert r.status_code == 200

    tags = await _person_tags(pid)
    assert tags == [{"photo_path": photo_path, "tag": "철수", "person_id": pid}]
    assert await _person_tags(9999) == []


async def test_delete_person_removes_photo_tags(admin_client):
    face_ids = await _seed_faces(1)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]
    await admin_client.post(f"/api/admin/faces/{face_ids[0]}/label", json={"person_id": pid})
    assert await _person_tags(pid) != []

    await admin_client.delete(f"/api/admin/people/{pid}")
    assert await _person_tags(pid) == []


# ── 크롭 서빙 ─────────────────────────────────────────────────────────


async def test_face_crop_serving(admin_client, tmp_path):
    from backend.models.ai_database import faces_dir

    r = await admin_client.get("/api/admin/faces/1/crop")
    assert r.status_code == 404  # 크롭 파일 없음

    os.makedirs(faces_dir(), exist_ok=True)
    with open(os.path.join(faces_dir(), "1.jpg"), "wb") as fp:
        fp.write(b"\xff\xd8\xff\xd9")
    r = await admin_client.get("/api/admin/faces/1/crop")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"


# ── AI 상태/잡 ────────────────────────────────────────────────────────


async def test_ai_status_and_jobs(admin_client):
    r = await admin_client.get("/api/admin/ai/status")
    stats = r.json()
    assert stats["photos"] == 0 and stats["faces"] == 0 and stats["recent_jobs"] == []
    assert stats["persons"] == 0 and stats["unassigned"] == 0

    r = await admin_client.post("/api/admin/ai/jobs", json={"type": "scan"})
    assert r.status_code == 201 and r.json()["duplicated"] is False
    job_id = r.json()["id"]

    # 같은 타입 pending 중복 방지
    r = await admin_client.post("/api/admin/ai/jobs", json={"type": "scan"})
    assert r.json() == {"id": job_id, "type": "scan", "duplicated": True}

    r = await admin_client.post("/api/admin/ai/jobs", json={"type": "invalid"})
    assert r.status_code == 400

    stats = (await admin_client.get("/api/admin/ai/status")).json()
    assert stats["recent_jobs"][0]["type"] == "scan"
    assert stats["recent_jobs"][0]["status"] == "pending"


async def test_tag_backfill_job_create_and_dedup(admin_client):
    """AI 태그 재계산(tag_backfill)도 scan/rematch와 동일한 일반 잡 생성·중복
    방지 경로를 탄다 — 전용 엔드포인트 없이 기존 POST /api/admin/ai/jobs 재사용."""
    r = await admin_client.post("/api/admin/ai/jobs", json={"type": "tag_backfill"})
    assert r.status_code == 201 and r.json()["duplicated"] is False
    job_id = r.json()["id"]

    r = await admin_client.post("/api/admin/ai/jobs", json={"type": "tag_backfill"})
    assert r.json() == {"id": job_id, "type": "tag_backfill", "duplicated": True}

    stats = (await admin_client.get("/api/admin/ai/status")).json()
    assert stats["recent_jobs"][0]["type"] == "tag_backfill"
    assert stats["recent_jobs"][0]["status"] == "pending"


async def test_path_tag_reset_job_create_and_dedup(admin_client):
    """폴더 태그 재계산(path_tag_reset)도 동일한 일반 잡 생성·중복 방지 경로를 탄다."""
    r = await admin_client.post("/api/admin/ai/jobs", json={"type": "path_tag_reset"})
    assert r.status_code == 201 and r.json()["duplicated"] is False
    job_id = r.json()["id"]

    r = await admin_client.post("/api/admin/ai/jobs", json={"type": "path_tag_reset"})
    assert r.json() == {"id": job_id, "type": "path_tag_reset", "duplicated": True}

    stats = (await admin_client.get("/api/admin/ai/status")).json()
    assert stats["recent_jobs"][0]["type"] == "path_tag_reset"
    assert stats["recent_jobs"][0]["status"] == "pending"


async def test_location_tag_reset_job_create_and_dedup(admin_client):
    """위치 태그 한글 재번역(location_tag_reset)도 동일한 일반 잡 생성·중복 방지 경로를 탄다."""
    r = await admin_client.post("/api/admin/ai/jobs", json={"type": "location_tag_reset"})
    assert r.status_code == 201 and r.json()["duplicated"] is False
    job_id = r.json()["id"]

    r = await admin_client.post("/api/admin/ai/jobs", json={"type": "location_tag_reset"})
    assert r.json() == {"id": job_id, "type": "location_tag_reset", "duplicated": True}

    stats = (await admin_client.get("/api/admin/ai/status")).json()
    assert stats["recent_jobs"][0]["type"] == "location_tag_reset"
    assert stats["recent_jobs"][0]["status"] == "pending"


async def test_ai_status_unassigned_excludes_labeled_and_matched(admin_client):
    """미분류(unassigned)는 라벨도 매칭도 없는 얼굴만 센다."""
    face_ids = await _seed_faces(3)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]

    await admin_client.post(
        "/api/admin/faces/batch-label", json={"face_ids": [face_ids[0]], "person_id": pid}
    )
    await _seed_match(face_ids[1], pid)
    # face_ids[2]는 라벨도 매칭도 없음 → 미분류

    stats = (await admin_client.get("/api/admin/ai/status")).json()
    assert stats["faces"] == 3
    assert stats["unassigned"] == 1
    assert stats["persons"] == 1


# ── 무시된 얼굴 재검토 ────────────────────────────────────────────────


async def test_review_ignored_job_requires_and_validates_target_person(admin_client):
    r = await admin_client.post("/api/admin/ai/jobs", json={"type": "review_ignored"})
    assert r.status_code == 400  # target_person_id 누락

    r = await admin_client.post(
        "/api/admin/ai/jobs", json={"type": "review_ignored", "target_person_id": 999}
    )
    assert r.status_code == 404  # 없는 인물


async def test_review_ignored_job_create_and_dedup_scoped_per_person(admin_client):
    pid_a = (await admin_client.post("/api/admin/people", json={"name": "인물A"})).json()["id"]
    pid_b = (await admin_client.post("/api/admin/people", json={"name": "인물B"})).json()["id"]

    r = await admin_client.post(
        "/api/admin/ai/jobs", json={"type": "review_ignored", "target_person_id": pid_a}
    )
    assert r.status_code == 201
    body = r.json()
    assert body["duplicated"] is False
    job_id = body["id"]

    # 같은 인물에 pending 잡이 있으면 중복 생성 대신 기존 잡 반환
    r = await admin_client.post(
        "/api/admin/ai/jobs", json={"type": "review_ignored", "target_person_id": pid_a}
    )
    assert r.json() == {"id": job_id, "type": "review_ignored", "duplicated": True}

    # 다른 인물은 별도 잡으로 생성 가능
    r = await admin_client.post(
        "/api/admin/ai/jobs", json={"type": "review_ignored", "target_person_id": pid_b}
    )
    assert r.status_code == 201 and r.json()["duplicated"] is False


async def test_review_ignored_status(admin_client):
    from backend.models.ai_database import _ai_db_path
    import aiosqlite

    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]

    r = await admin_client.get(f"/api/admin/people/{pid}/review-ignored-status")
    assert r.status_code == 200 and r.json() == {"job": None}

    r = await admin_client.post(
        "/api/admin/ai/jobs", json={"type": "review_ignored", "target_person_id": pid}
    )
    job_id = r.json()["id"]

    r = await admin_client.get(f"/api/admin/people/{pid}/review-ignored-status")
    body = r.json()
    assert body["job"]["id"] == job_id
    assert body["job"]["status"] == "pending"

    # 워커가 완료 처리했다고 가정 (jobs.status만 워커가 갱신)
    async with aiosqlite.connect(_ai_db_path()) as db:
        await db.execute(
            "UPDATE jobs SET status='done', finished_at=CURRENT_TIMESTAMP WHERE id=?",
            (job_id,),
        )
        await db.commit()

    r = await admin_client.get(f"/api/admin/people/{pid}/review-ignored-status")
    assert r.json()["job"]["status"] == "done"

    r = await admin_client.get("/api/admin/people/999/review-ignored-status")
    assert r.status_code == 404


async def test_ignored_candidates_list_filters_and_orders(admin_client, client):
    from backend.models.ai_database import _ai_db_path
    import aiosqlite

    face_ids = await _seed_faces(3)
    pid = (await admin_client.post("/api/admin/people", json={"name": "지우"})).json()["id"]

    # 워커가 review_ignored 잡을 처리했다고 가정하고 후보 직접 삽입
    async with aiosqlite.connect(_ai_db_path()) as db:
        await db.execute(
            "INSERT INTO ignored_review_candidates (face_id, person_id, score) VALUES (?, ?, ?)",
            (face_ids[0], pid, 0.6),
        )
        await db.execute(
            "INSERT INTO ignored_review_candidates (face_id, person_id, score) VALUES (?, ?, ?)",
            (face_ids[1], pid, 0.9),
        )
        await db.execute(
            "INSERT INTO ignored_review_candidates (face_id, person_id, score) VALUES (?, ?, ?)",
            (face_ids[2], pid, 0.7),
        )
        await db.commit()

    # 아직 재검토가 '완료'로 기록된 잡이 없으므로 reviewed_at은 null
    r = await admin_client.get(f"/api/admin/people/{pid}/ignored-candidates")
    assert r.status_code == 200
    body = r.json()
    assert [c["face_id"] for c in body["candidates"]] == [face_ids[1], face_ids[2], face_ids[0]]
    assert body["reviewed_at"] is None

    # face_ids[1]이 이미 이 인물로 확정되면 후보 목록에서 자동 제외
    await admin_client.post(f"/api/admin/faces/{face_ids[1]}/label", json={"person_id": pid})
    body = (await admin_client.get(f"/api/admin/people/{pid}/ignored-candidates")).json()
    assert [c["face_id"] for c in body["candidates"]] == [face_ids[2], face_ids[0]]

    # 완료된 잡이 기록되면 reviewed_at이 그 finished_at으로 채워짐
    job_id = (await admin_client.post(
        "/api/admin/ai/jobs", json={"type": "review_ignored", "target_person_id": pid}
    )).json()["id"]
    async with aiosqlite.connect(_ai_db_path()) as db:
        await db.execute(
            "UPDATE jobs SET status='done', finished_at=CURRENT_TIMESTAMP WHERE id=?",
            (job_id,),
        )
        await db.commit()
    body = (await admin_client.get(f"/api/admin/people/{pid}/ignored-candidates")).json()
    assert body["reviewed_at"] is not None

    # 없는 인물 404
    r = await admin_client.get("/api/admin/people/999/ignored-candidates")
    assert r.status_code == 404

    # 인증 필요
    del client.headers["Authorization"]
    r = await client.get(f"/api/admin/people/{pid}/ignored-candidates")
    assert r.status_code in (401, 403)


# ── AI 설정 (야간 스캔 시각) ──────────────────────────────────────────

# 카테고리 플래그는 키가 없으면 기본 true(이 기능 도입 이전과 동일 동작 유지).
_DEFAULT_CATEGORY_FLAGS = {
    "face_enabled": True, "location_enabled": True,
    "path_enabled": True, "ai_tag_enabled": True,
}


async def test_ai_settings_get_and_update(admin_client, client):
    # 미설정 시 null (카테고리 플래그는 기본 true)
    r = await admin_client.get("/api/admin/ai/settings")
    assert r.status_code == 200
    assert r.json() == {"scan_hour": None, "tag_threshold": None, **_DEFAULT_CATEGORY_FLAGS}

    # 설정 저장 → 조회 반영
    r = await admin_client.patch("/api/admin/ai/settings", json={"scan_hour": 4})
    assert r.status_code == 200
    assert r.json() == {"scan_hour": 4, "tag_threshold": None, **_DEFAULT_CATEGORY_FLAGS}
    r = await admin_client.get("/api/admin/ai/settings")
    assert r.json() == {"scan_hour": 4, "tag_threshold": None, **_DEFAULT_CATEGORY_FLAGS}

    # 덮어쓰기
    await admin_client.patch("/api/admin/ai/settings", json={"scan_hour": 23})
    assert (await admin_client.get("/api/admin/ai/settings")).json() == {
        "scan_hour": 23,
        "tag_threshold": None,
        **_DEFAULT_CATEGORY_FLAGS,
    }

    # 범위 밖 422
    r = await admin_client.patch("/api/admin/ai/settings", json={"scan_hour": 24})
    assert r.status_code == 422
    r = await admin_client.patch("/api/admin/ai/settings", json={"scan_hour": -1})
    assert r.status_code == 422

    # 인증 필요
    del client.headers["Authorization"]
    r = await client.get("/api/admin/ai/settings")
    assert r.status_code in (401, 403)
    r = await client.patch("/api/admin/ai/settings", json={"scan_hour": 3})
    assert r.status_code in (401, 403)


async def test_ai_settings_tag_threshold(admin_client):
    # 미설정 시 null, scan_hour와 독립적으로 갱신
    r = await admin_client.patch("/api/admin/ai/settings", json={"tag_threshold": 0.3})
    assert r.status_code == 200
    assert r.json() == {"scan_hour": None, "tag_threshold": 0.3, **_DEFAULT_CATEGORY_FLAGS}

    # scan_hour를 건드리지 않고 tag_threshold만 갱신
    await admin_client.patch("/api/admin/ai/settings", json={"scan_hour": 5})
    r = await admin_client.patch("/api/admin/ai/settings", json={"tag_threshold": 0.18})
    assert r.json() == {"scan_hour": 5, "tag_threshold": 0.18, **_DEFAULT_CATEGORY_FLAGS}

    # 범위 밖 422
    r = await admin_client.patch("/api/admin/ai/settings", json={"tag_threshold": 1.5})
    assert r.status_code == 422
    r = await admin_client.patch("/api/admin/ai/settings", json={"tag_threshold": -0.1})
    assert r.status_code == 422

    # body가 빈 객체면 값 변경 없이 현재 상태만 반환
    r = await admin_client.patch("/api/admin/ai/settings", json={})
    assert r.status_code == 200
    assert r.json() == {"scan_hour": 5, "tag_threshold": 0.18, **_DEFAULT_CATEGORY_FLAGS}


async def test_ai_settings_category_flags(admin_client):
    # 기본값 — 전부 true
    r = await admin_client.get("/api/admin/ai/settings")
    assert r.json() == {"scan_hour": None, "tag_threshold": None, **_DEFAULT_CATEGORY_FLAGS}

    # 하나만 끄기 — 나머지 키는 그대로 유지
    r = await admin_client.patch("/api/admin/ai/settings", json={"face_enabled": False})
    assert r.status_code == 200
    assert r.json() == {
        "scan_hour": None, "tag_threshold": None,
        "face_enabled": False, "location_enabled": True,
        "path_enabled": True, "ai_tag_enabled": True,
    }

    # 여러 개 동시에 끄기
    r = await admin_client.patch(
        "/api/admin/ai/settings",
        json={"location_enabled": False, "path_enabled": False, "ai_tag_enabled": False},
    )
    assert r.json() == {
        "scan_hour": None, "tag_threshold": None,
        "face_enabled": False, "location_enabled": False,
        "path_enabled": False, "ai_tag_enabled": False,
    }

    # 다시 켜기
    r = await admin_client.patch("/api/admin/ai/settings", json={"face_enabled": True})
    assert r.json()["face_enabled"] is True
    assert r.json()["location_enabled"] is False  # 다른 플래그는 안 건드림


# ── 카테고리별 DB 삭제 (purge) ────────────────────────────────────────

async def _row_count(table: str, where: str = "") -> int:
    from backend.models.ai_database import _ai_db_path

    async with aiosqlite.connect(_ai_db_path()) as db:
        cur = await db.execute(f"SELECT COUNT(*) FROM {table} {where}")
        (count,) = await cur.fetchone()
    return count


async def test_purge_rejects_unknown_category(admin_client):
    r = await admin_client.post("/api/admin/ai/categories/nope/purge")
    assert r.status_code == 400


async def test_purge_rejects_while_category_enabled(admin_client):
    # 기본값(true)인 상태에서 삭제 시도 → 409, 데이터 보존
    face_ids = await _seed_faces(2)
    r = await admin_client.post("/api/admin/ai/categories/face/purge")
    assert r.status_code == 409
    assert await _row_count("faces") == len(face_ids)


async def test_purge_face_keeps_persons_but_clears_faces_and_person_tags(admin_client):
    from backend.models.ai_database import _ai_db_path

    face_ids = await _seed_faces(2)
    async with aiosqlite.connect(_ai_db_path()) as db:
        cur = await db.execute("INSERT INTO persons (name) VALUES ('철수')")
        person_id = cur.lastrowid
        await db.execute(
            "INSERT INTO face_labels (face_id, person_id) VALUES (?, ?)", (face_ids[0], person_id)
        )
        await db.execute(
            "INSERT INTO photo_tags (photo_path, tag, source, person_id) VALUES (?, ?, 'person', ?)",
            ("2024/photo_0.jpg", "철수", person_id),
        )
        await db.execute(
            "INSERT INTO photos_analyzed (path, mtime, face_count) VALUES (?, ?, ?)",
            ("2024/photo_0.jpg", 1.0, 1),
        )
        await db.commit()

    await admin_client.patch("/api/admin/ai/settings", json={"face_enabled": False})
    r = await admin_client.post("/api/admin/ai/categories/face/purge")
    assert r.status_code == 200
    assert r.json() == {"category": "face", "purged": True}

    assert await _row_count("faces") == 0
    assert await _row_count("face_labels") == 0  # FK CASCADE
    assert await _row_count("photo_tags", "WHERE source = 'person'") == 0
    assert await _row_count("photos_analyzed", "WHERE face_count != 0") == 0
    # persons(인물 프로필)는 유지 — 나중에 재스캔 시 같은 인물과 다시 매칭 가능
    assert await _row_count("persons", f"WHERE id = {person_id}") == 1


async def test_purge_location_clears_locations_and_tags(admin_client):
    from backend.models.ai_database import _ai_db_path

    async with aiosqlite.connect(_ai_db_path()) as db:
        await db.execute(
            "INSERT INTO photo_locations (photo_path, city, country) VALUES (?, ?, ?)",
            ("2024/a.jpg", "서울", "대한민국"),
        )
        await db.execute(
            "INSERT INTO photo_tags (photo_path, tag, source) VALUES (?, ?, 'location')",
            ("2024/a.jpg", "서울"),
        )
        await db.commit()

    await admin_client.patch("/api/admin/ai/settings", json={"location_enabled": False})
    r = await admin_client.post("/api/admin/ai/categories/location/purge")
    assert r.status_code == 200
    assert await _row_count("photo_locations") == 0
    assert await _row_count("photo_tags", "WHERE source = 'location'") == 0


async def test_purge_ai_tag_clears_embeddings_and_tags(admin_client):
    from backend.models.ai_database import _ai_db_path

    async with aiosqlite.connect(_ai_db_path()) as db:
        await db.execute(
            "INSERT INTO photo_embeddings (photo_path, embedding) VALUES (?, ?)",
            ("2024/a.jpg", b"\x00" * 8),
        )
        await db.execute(
            "INSERT INTO photo_tags (photo_path, tag, source) VALUES (?, ?, 'ai')",
            ("2024/a.jpg", "캠핑"),
        )
        await db.commit()

    await admin_client.patch("/api/admin/ai/settings", json={"ai_tag_enabled": False})
    r = await admin_client.post("/api/admin/ai/categories/ai_tag/purge")
    assert r.status_code == 200
    assert await _row_count("photo_embeddings") == 0
    assert await _row_count("photo_tags", "WHERE source = 'ai'") == 0


async def test_purge_path_clears_tags_and_resets_path_tag_done(admin_client):
    from backend.models.ai_database import _ai_db_path

    async with aiosqlite.connect(_ai_db_path()) as db:
        await db.execute(
            "INSERT INTO photo_tags (photo_path, tag, source) VALUES (?, ?, 'path')",
            ("2024/a.jpg", "서울대공원"),
        )
        await db.execute(
            "INSERT INTO photos_analyzed (path, mtime, path_tag_done) VALUES (?, ?, 1)",
            ("2024/a.jpg", 1.0),
        )
        await db.commit()

    await admin_client.patch("/api/admin/ai/settings", json={"path_enabled": False})
    r = await admin_client.post("/api/admin/ai/categories/path/purge")
    assert r.status_code == 200
    assert await _row_count("photo_tags", "WHERE source = 'path'") == 0
    assert await _row_count("photos_analyzed", "WHERE path_tag_done != 0") == 0


async def test_purge_requires_auth(client):
    r = await client.post("/api/admin/ai/categories/face/purge")
    assert r.status_code in (401, 403)
