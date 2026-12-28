import unittest
from datetime import datetime, timedelta, timezone

from mongomock_motor import AsyncMongoMockClient

from app.community.enums import PostStatus, PostType
from app.community.repositories.post import PostRepository

ENGAGEMENT = ("comments", "likes", "reports")


class TestBirthdayPurge(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.db = AsyncMongoMockClient()["test"]
        self.repo = PostRepository(self.db)
        self.now = datetime.now(timezone.utc)

    async def _add(self, post_id, post_type, expires_at, status=PostStatus.APPROVED):
        await self.db["posts"].insert_one({
            "_id": post_id,
            "type": post_type.value,
            "expiresAt": expires_at,
            "moderation": {"status": status.value},
        })
        for name in ENGAGEMENT:
            await self.db[name].insert_one({"postId": post_id})

    async def _ids(self, name, field):
        return {doc[field] async for doc in self.db[name].find({})}

    async def test_deletes_only_finished_birthdays_with_their_engagement(self):
        past = self.now - timedelta(minutes=1)
        future = self.now + timedelta(hours=1)
        await self._add("over", PostType.BIRTHDAY, past)
        await self._add("over_deleted", PostType.BIRTHDAY, past, PostStatus.DELETED)
        await self._add("today", PostType.BIRTHDAY, future)
        await self._add("today_deleted", PostType.BIRTHDAY, future, PostStatus.DELETED)
        await self._add("marriage", PostType.MARRIAGE_SUCCESS, past)

        self.assertEqual(await self.repo.purge_expired_birthday_posts(), 2)

        kept = {"today", "today_deleted", "marriage"}
        self.assertEqual(await self._ids("posts", "_id"), kept)
        for name in ENGAGEMENT:
            self.assertEqual(await self._ids(name, "postId"), kept)

    async def test_photo_update_purge_leaves_birthdays_alone(self):
        past = self.now - timedelta(minutes=1)
        await self._add("photo", PostType.PROFILE_PHOTO_UPDATE, past)
        await self._add("birthday", PostType.BIRTHDAY, past)

        self.assertEqual(await self.repo.purge_expired_photo_update_posts(), 1)
        self.assertEqual(await self._ids("posts", "_id"), {"birthday"})


if __name__ == "__main__":
    unittest.main()
