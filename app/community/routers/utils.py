import logging
from fastapi.concurrency import run_in_threadpool
from firebase_admin import firestore
from app.community.models.post import AuthorSnapshot, ProfileSnapshot
from app.community.enums import PostType
from app.core.dependencies import AuthenticatedUser, ADMIN
from app.core.exceptions import ForbiddenException
from database import db_manager

logger = logging.getLogger(__name__)

_UNSAFE_SUFFIX = "--unsafe"


def extract_stable_image_key(url: str) -> str:
    """Image URL without its download token / `--unsafe` marker (stable across token rotation)."""
    if not isinstance(url, str):
        return ""
    clean = url.strip()
    if clean.endswith(_UNSAFE_SUFFIX):
        clean = clean[: -len(_UNSAFE_SUFFIX)]
    q_idx = clean.find("?")
    return clean[:q_idx] if q_idx != -1 else clean


def is_safe_image_url(url: str) -> bool:
    return isinstance(url, str) and bool(url.strip()) and not url.strip().endswith(_UNSAFE_SUFFIX)


def select_verified_profile_images(profile_data: dict, requested_urls: list[str]) -> tuple[list[str], list[str]]:
    """
    Matches `requested_urls` against the profile's current `images` by stable storage key.

    Returns `(safe_urls, target_keys)`:
      - `target_keys`: keys of requested images that really are on the profile (any moderation state)
      - `safe_urls`: current profile URLs for those keys that have passed moderation, in profile order

    Images still pending moderation (`--unsafe`) are kept in `target_keys` only; feed
    enrichment swaps in their URLs once moderation approves them.
    """
    requested_keys = {extract_stable_image_key(u) for u in requested_urls or []}
    requested_keys.discard("")
    profile_images = [u for u in (profile_data.get("images") or []) if isinstance(u, str)]

    target_keys: list[str] = []
    safe_urls: list[str] = []
    for u in profile_images:
        key = extract_stable_image_key(u)
        if key in requested_keys and key not in target_keys:
            target_keys.append(key)
            if is_safe_image_url(u):
                safe_urls.append(u)
    return safe_urls, target_keys


def _fetch_profile_from_firestore(profile_id: str) -> dict:
    try:
        db = firestore.client()
        doc = db.collection("profiles").document(profile_id).get()
        if doc.exists:
            return doc.to_dict() or {}
    except Exception as e:
        logger.error("Failed to fetch profile %s from Firestore: %s", profile_id, e)
    return {}


async def verify_profile_ownership_and_eligibility(
    profile_id: str,
    current_user: AuthenticatedUser,
) -> dict:
    """
    Verifies using the authenticated user's Firebase UID that:
      1. `profiles/{profile_id}` exists in Firestore (or MongoDB fallback).
      2. `creator_id == current_user.uid` (unless ADMIN).
      3. `active is True` and `is_verified is True`.
    """
    profile_data = await run_in_threadpool(_fetch_profile_from_firestore, profile_id)
    if not profile_data:
        try:
            profiles_coll = db_manager.get_collection()
            profile_data = await profiles_coll.find_one({"_id": profile_id}) or {}
        except Exception:
            profile_data = {}

    if not profile_data:
        raise ForbiddenException(message="Profile not found.")

    creator_id = str(profile_data.get("creator_id") or "").strip()
    if ADMIN not in current_user.roles and creator_id != current_user.uid:
        raise ForbiddenException(
            message="You can only create a photo update post for your own profile."
        )

    if profile_data.get("active") is not True or profile_data.get("is_verified") is not True:
        raise ForbiddenException(
            message="Only active and verified profiles can publish photo update posts."
        )

    return profile_data

def _fetch_user_from_firestore(uid: str) -> dict:
    try:
        db = firestore.client()
        doc_ref = db.collection("users").document(uid)
        doc = doc_ref.get()
        if doc.exists:
            return doc.to_dict() or {}
        return {}
    except Exception as e:
        logger.error("Failed to fetch user %s from Firestore: %s", uid, e)
        return {}

async def get_author_snapshot_from_firestore(current_user: AuthenticatedUser) -> AuthorSnapshot:
    """
    Fetches the AuthorSnapshot from the Firebase 'users' collection.
    Falls back to claims if the document is not found or fails.
    """
    user_data = await run_in_threadpool(_fetch_user_from_firestore, current_user.uid)
    
    profile_ids = user_data.get("profile_ids", [])
    profile_id = profile_ids[0] if profile_ids else None
    
    return AuthorSnapshot(
        userId=current_user.uid,
        profileId=profile_id or current_user.claims.get("profileId", "unknown"),
        fullName=user_data.get("displayName", current_user.name or current_user.email or "Community Member"),
        verified=user_data.get("is_verified", current_user.claims.get("verified", False)),
        paidMember=user_data.get("status", current_user.claims.get("paidMember", False))
    )

async def get_profile_snapshot_from_mongo(profile_id: str) -> ProfileSnapshot:
    """
    Fetches basic profile info from the MongoDB 'profiles' collection to populate Post metadata.
    """
    if not profile_id:
        return ProfileSnapshot(profileId="", fullName="Unknown")

    try:
        profiles_coll = db_manager.get_collection()
        # MongoDB uses string 'original_id' for Firebase uid, or string '_id'
        profile_data = await profiles_coll.find_one({"original_id": profile_id})
        if not profile_data:
            profile_data = await profiles_coll.find_one({"_id": profile_id})
            
        if not profile_data:
            return ProfileSnapshot(profileId=profile_id, fullName="Member")
            
        # Determine display name
        first_name = profile_data.get("first_name", "")
        last_name = profile_data.get("last_name", "")
        full_name = f"{first_name} {last_name}".strip()
        if not full_name:
            full_name = "Member"
            
        # Determine image URL
        image_url = None
        images = profile_data.get("images", [])
        if images and isinstance(images, list) and len(images) > 0:
            image_url = images[0]
        elif profile_data.get("biodata_image_url"):
            image_url = profile_data.get("biodata_image_url")
            
        return ProfileSnapshot(
            profileId=profile_id,
            fullName=full_name,
            imageUrl=image_url
        )
    except Exception as e:
        logger.error("Failed to fetch profile %s from MongoDB: %s", profile_id, e)
        return ProfileSnapshot(profileId=profile_id, fullName="Member")

async def enrich_posts_with_profile_snapshots(
    posts_data: list[dict],
    hide_empty_photo_updates: bool = False,
) -> list[dict]:
    """
    Iterates through serialized post dictionaries and asynchronously resolves:
      - profile snapshots for MARRIAGE_SUCCESS posts
      - live token-rotated & SafeSearch-approved image URLs for PROFILE_PHOTO_UPDATE posts
    """
    enriched: list[dict] = []
    for post in posts_data:
        post_type = post.get("type")
        if post_type == PostType.MARRIAGE_SUCCESS:
            metadata = post.get("metadata", {})
            if metadata:
                p1_id = metadata.get("person1ProfileId")
                p2_id = metadata.get("person2ProfileId")
                if p1_id:
                    p1_snap = await get_profile_snapshot_from_mongo(p1_id)
                    metadata["person1Snapshot"] = p1_snap.model_dump(mode="json")
                if p2_id:
                    p2_snap = await get_profile_snapshot_from_mongo(p2_id)
                    metadata["person2Snapshot"] = p2_snap.model_dump(mode="json")
            enriched.append(post)

        elif post_type == PostType.BIRTHDAY:
            # Show the profile's current approved gallery (token-rotation safe, excludes
            # photos pending/failed moderation, includes photos added after generation).
            metadata = post.get("metadata") or {}
            profile_id = str(metadata.get("profileId") or "").strip()
            if profile_id and isinstance(post.get("content"), dict):
                try:
                    profile_doc = await db_manager.get_collection().find_one({"_id": profile_id}, {"images": 1})
                except Exception as e:
                    profile_doc = None
                    logger.warning("Could not enrich BIRTHDAY images for %s: %s", profile_id, e)
                if profile_doc is not None:
                    live_safe = [u for u in (profile_doc.get("images") or []) if is_safe_image_url(u)]
                    if live_safe:
                        post["content"]["images"] = live_safe
            enriched.append(post)

        elif post_type == PostType.PROFILE_PHOTO_UPDATE:
            metadata = post.get("metadata") or {}
            profile_id = str(metadata.get("profileId") or "").strip()
            profile_doc = None
            if profile_id:
                try:
                    profiles_coll = db_manager.get_collection()
                    profile_doc = await profiles_coll.find_one({"_id": profile_id})
                except Exception as e:
                    logger.warning("Could not enrich PROFILE_PHOTO_UPDATE %s from Mongo: %s", profile_id, e)

            if profile_doc is not None:
                if profile_doc.get("active") is not True or profile_doc.get("is_verified") is not True:
                    if hide_empty_photo_updates:
                        continue

                live_images = profile_doc.get("images") or []
                target_keys = set(metadata.get("targetImageKeys") or [])
                if not target_keys:
                    content_imgs = (post.get("content") or {}).get("images") or []
                    target_keys = {extract_stable_image_key(u) for u in content_imgs if extract_stable_image_key(u)}

                # Map live profile images by stable storage path so token rotations stay valid
                resolved_safe_images = [
                    u for u in live_images
                    if is_safe_image_url(u) and extract_stable_image_key(u) in target_keys
                ]
                any_known_in_profile = any(
                    extract_stable_image_key(u) in target_keys for u in live_images
                )

                if any_known_in_profile:
                    if not resolved_safe_images and hide_empty_photo_updates:
                        # Currently undergoing SafeSearch token rotation (--unsafe) or flagged unsafe
                        continue
                    if isinstance(post.get("content"), dict) and resolved_safe_images:
                        # Show the whole approved gallery: new photos first, then the rest.
                        other_safe_images = [
                            u for u in live_images
                            if is_safe_image_url(u) and extract_stable_image_key(u) not in target_keys
                        ]
                        post["content"]["images"] = resolved_safe_images + other_safe_images
                        if isinstance(post.get("metadata"), dict):
                            post["metadata"]["newImagesCount"] = len(resolved_safe_images)
                    if isinstance(post.get("author"), dict) and resolved_safe_images:
                        post["author"]["profileImage"] = resolved_safe_images[0]
                elif live_images is not None and hide_empty_photo_updates:
                    # User deleted all the new photos from their profile
                    continue

            enriched.append(post)
        else:
            enriched.append(post)

    return enriched
