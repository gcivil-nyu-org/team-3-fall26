import io
import tempfile

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from community.keys import (
    GOOGLE,
    FARMERS_MARKET,
    GROCERY,
    farmers_market_key,
    google_key,
    grocery_key,
)
from community.models import (
    CommunitySubject,
    PlaceEnrichment,
    PlaceReview,
    UserComment,
    UserPhoto,
    UserRating,
)
from community.views import PHOTO_MAX_BYTES
from nycfood.test_utils import ALL_DATABASES


def _png():
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buffer, "PNG")
    return SimpleUploadedFile("meal.png", buffer.getvalue(), content_type="image/png")


class PinKeyTests(SimpleTestCase):
    def test_google_key(self):
        self.assertEqual(google_key("ChIJtest"), "google:ChIJtest")

    def test_grocery_key(self):
        self.assertEqual(
            grocery_key("Healthy Corner", "100 Main St", "11201"),
            "Healthy Corner|100 Main St|11201",
        )

    def test_farmers_market_key(self):
        self.assertEqual(
            farmers_market_key(2026, "Union Square Greenmarket", "E 17th St"),
            "2026|Union Square Greenmarket|E 17th St",
        )


class CommunityPanelTests(TestCase):
    databases = ALL_DATABASES

    def setUp(self):
        self.user = User.objects.create_user(
            username="foodie", password="sTr0ngPass!2026x"
        )
        self.kind = GOOGLE
        self.key = google_key("1")
        place = PlaceEnrichment.objects.create(
            kind=GOOGLE,
            key=self.key,
            place_id="1",
            display_name="Joe's Pizza",
            rating=4.5,
            user_rating_count=10,
        )
        PlaceReview.objects.create(
            place=place,
            author_name="Sam",
            rating=5,
            text="Best slice.",
            relative_time="a week ago",
        )

    def _detail(self):
        return reverse("community:detail", kwargs={"kind": self.kind, "key": self.key})

    def test_public_payload_includes_google_reviews(self):
        response = self.client.get(
            self._detail(), {"name": "Joe's Pizza", "address": "1 Main St"}
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["authenticated"])
        self.assertEqual(payload["google"]["rating"], 4.5)
        self.assertEqual(payload["google"]["reviews"][0]["text"], "Best slice.")
        self.assertEqual(payload["comments"], [])
        self.assertIsNone(payload["average_rating"])

    def test_post_requires_login(self):
        response = self.client.post(
            reverse("community:rate", kwargs={"kind": self.kind, "key": self.key}),
            {"rating": "5"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response.url)

    def test_rating_is_replaced_for_the_same_user(self):
        self.client.force_login(self.user)
        rate = reverse("community:rate", kwargs={"kind": self.kind, "key": self.key})
        first = self.client.post(rate, {"rating": "4", "name": "Joe's Pizza"})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["user_rating"], 4)
        second = self.client.post(rate, {"rating": "2"})
        self.assertEqual(second.json()["user_rating"], 2)
        self.assertEqual(second.json()["average_rating"], 2.0)
        self.assertEqual(UserRating.objects.count(), 1)
        rejected = self.client.post(rate, {"rating": "9"})
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(UserRating.objects.get().score, 2)

    def test_comment_is_saved(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("community:comment", kwargs={"kind": self.kind, "key": self.key}),
            {"text": "  Crowded but worth it.  "},
        )
        self.assertEqual(response.status_code, 200)
        comment = response.json()["comments"][0]
        self.assertEqual(comment["text"], "Crowded but worth it.")
        self.assertEqual(comment["author"], "foodie")
        self.assertEqual(comment["replies"], [])
        self.assertEqual(comment["photos"], [])
        self.assertEqual(response.json()["created_comment_id"], comment["id"])
        self.assertEqual(UserComment.objects.count(), 1)

        empty = self.client.post(
            reverse("community:comment", kwargs={"kind": self.kind, "key": self.key}),
            {"text": "   "},
        )
        self.assertEqual(empty.status_code, 400)
        self.assertEqual(UserComment.objects.count(), 1)

    def test_review_update_preserves_comment_and_rating_identity(self):
        self.client.force_login(self.user)
        args = {"kind": self.kind, "key": self.key}
        rate_url = reverse("community:rate", kwargs=args)
        comment_url = reverse("community:comment", kwargs=args)
        first = self.client.post(rate_url, {"rating": "4", "text": "First review."})
        self.assertEqual(first.status_code, 200)
        original = UserComment.objects.get()
        self.client.post(
            comment_url, {"parent_id": original.id, "text": "Existing reply."}
        )
        UserPhoto.objects.create(
            subject=original.subject,
            comment=original,
            user_id=self.user.id,
            image="community/existing.jpg",
        )

        second = self.client.post(rate_url, {"rating": "5", "text": "Updated review."})
        self.assertEqual(second.status_code, 200)
        payload = second.json()
        self.assertEqual(payload["created_comment_id"], original.id)
        self.assertEqual((payload["average_rating"], payload["rating_count"]), (5.0, 1))
        (review,) = payload["comments"]
        self.assertEqual(
            (review["id"], review["text"]), (original.id, "Updated review.")
        )
        self.assertEqual(review["replies"][0]["text"], "Existing reply.")
        self.assertEqual(len(review["photos"]), 1)
        self.assertEqual(UserComment.objects.filter(parent__isnull=True).count(), 1)

        rating_only = self.client.post(rate_url, {"rating": "3"})
        self.assertEqual(rating_only.json()["comments"][0]["text"], "Updated review.")
        invalid = self.client.post(rate_url, {"rating": "4", "text": "x" * 2001})
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(UserRating.objects.get().score, 3)

    def test_rating_updates_preserve_unlinked_top_level_comments(self):
        self.client.force_login(self.user)
        subject = CommunitySubject.objects.create(kind=self.kind, key=self.key)
        UserRating.objects.create(subject=subject, user_id=self.user.id, score=3)
        older = UserComment.objects.create(
            subject=subject, user_id=self.user.id, text="Unlinked earlier comment."
        )
        url = reverse("community:rate", kwargs={"kind": self.kind, "key": self.key})
        first = self.client.post(url, {"rating": "4", "text": "First linked review."})
        review_id = first.json()["created_comment_id"]
        self.assertNotEqual(review_id, older.pk)
        later = UserComment.objects.create(
            subject=subject, user_id=self.user.id, text="Unlinked newer comment."
        )

        edited = self.client.post(url, {"rating": "5", "text": "Edited linked review."})
        payload = edited.json()
        self.assertEqual(payload["created_comment_id"], review_id)
        (review,) = (comment for comment in payload["comments"] if comment["rating"])
        self.assertEqual((review["id"], review["rating"]), (review_id, 5))
        self.assertEqual(review["text"], "Edited linked review.")
        self.assertEqual(UserRating.objects.get().review_comment_id, review_id)
        older.refresh_from_db()
        later.refresh_from_db()
        self.assertEqual(older.text, "Unlinked earlier comment.")
        self.assertEqual(later.text, "Unlinked newer comment.")
        self.assertEqual(UserComment.objects.count(), 3)

    def test_earlier_review_comments_keep_their_thread_without_a_second_rating(self):
        subject = CommunitySubject.objects.create(kind=self.kind, key=self.key)
        early = UserComment.objects.create(
            subject=subject, user_id=self.user.id, text="Earlier review."
        )
        UserComment.objects.create(
            subject=subject, parent=early, user_id=self.user.id, text="Earlier reply."
        )
        latest = UserComment.objects.create(
            subject=subject, user_id=self.user.id, text="Current review."
        )
        UserRating.objects.create(subject=subject, user_id=self.user.id, score=5)

        payload = self.client.get(self._detail()).json()
        current, previous = payload["comments"]
        self.assertEqual((current["id"], current["rating"]), (latest.id, 5))
        self.assertEqual(previous["id"], early.id)
        self.assertIsNone(previous["rating"])
        self.assertTrue(previous["earlier_review"])
        self.assertEqual(previous["replies"][0]["text"], "Earlier reply.")

    def test_comment_carries_author_rating(self):
        """Healthy Eats review rows show the author's stars (Testing Party #200)."""
        self.client.force_login(self.user)
        comment_url = reverse(
            "community:comment", kwargs={"kind": self.kind, "key": self.key}
        )
        rate_url = reverse(
            "community:rate", kwargs={"kind": self.kind, "key": self.key}
        )
        unrated = self.client.post(comment_url, {"text": "No stars yet."})
        self.assertIsNone(unrated.json()["comments"][0]["rating"])

        self.client.post(rate_url, {"rating": "2"})
        payload = self.client.get(self._detail()).json()
        comment = payload["comments"][0]
        self.assertEqual(comment["rating"], 2)
        self.assertEqual(payload["average_rating"], 2.0)

        self.client.post(
            comment_url, {"text": "Agreed!", "parent_id": str(comment["id"])}
        )
        reply = self.client.get(self._detail()).json()["comments"][0]["replies"][0]
        self.assertNotIn("rating", reply)

    def test_reply_and_comment_photo(self):
        self.client.force_login(self.user)
        comment_url = reverse(
            "community:comment", kwargs={"kind": self.kind, "key": self.key}
        )
        photo_url = reverse(
            "community:photo", kwargs={"kind": self.kind, "key": self.key}
        )
        parent = self.client.post(comment_url, {"text": "Try the slices."})
        parent_id = parent.json()["created_comment_id"]

        reply = self.client.post(
            comment_url, {"text": "Agreed!", "parent_id": parent_id}
        )
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(len(reply.json()["comments"]), 1)
        self.assertEqual(reply.json()["comments"][0]["replies"][0]["text"], "Agreed!")
        self.assertEqual(UserComment.objects.count(), 2)

        nested = self.client.post(
            comment_url,
            {
                "text": "too deep",
                "parent_id": reply.json()["created_comment_id"],
            },
        )
        self.assertEqual(nested.status_code, 400)
        self.assertEqual(UserComment.objects.count(), 2)

        with tempfile.TemporaryDirectory() as media_root, override_settings(
            MEDIA_ROOT=media_root
        ):
            saved = self.client.post(
                photo_url, {"photo": _png(), "comment_id": parent_id}
            )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["photos"], [])
        self.assertEqual(len(saved.json()["comments"][0]["photos"]), 1)
        self.assertEqual(UserPhoto.objects.get().comment_id, parent_id)

    def test_comment_under_google_review(self):
        self.client.force_login(self.user)
        review = PlaceReview.objects.get(author_name="Sam")
        response = self.client.post(
            reverse("community:comment", kwargs={"kind": self.kind, "key": self.key}),
            {"text": "Same here!", "google_review_id": review.id},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["comments"], [])
        google_comments = payload["google"]["reviews"][0]["comments"]
        self.assertEqual(google_comments[0]["text"], "Same here!")
        self.assertEqual(UserComment.objects.get().google_review_id, review.id)

    def test_photo_upload_and_rejection(self):
        self.client.force_login(self.user)
        url = reverse("community:photo", kwargs={"kind": self.kind, "key": self.key})
        rejected = self.client.post(
            url,
            {
                "photo": SimpleUploadedFile(
                    "note.txt", b"hello", content_type="text/plain"
                )
            },
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(UserPhoto.objects.count(), 0)

        with tempfile.TemporaryDirectory() as media_root, override_settings(
            MEDIA_ROOT=media_root
        ):
            saved = self.client.post(url, {"photo": _png()})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(len(saved.json()["photos"]), 1)
        self.assertTrue(saved.json()["photos"][0]["url"])
        self.assertIsNone(UserPhoto.objects.get().comment_id)
        self.assertEqual(UserPhoto.objects.count(), 1)

    def test_photo_rejects_oversized_upload(self):
        self.client.force_login(self.user)
        url = reverse("community:photo", kwargs={"kind": self.kind, "key": self.key})
        rejected = self.client.post(
            url,
            {
                "photo": SimpleUploadedFile(
                    "huge.png",
                    b"x" * (PHOTO_MAX_BYTES + 1),
                    content_type="image/png",
                )
            },
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("8 MB or smaller", rejected.json()["error"])
        self.assertEqual(UserPhoto.objects.count(), 0)

    def test_unknown_kind_is_not_found(self):
        response = self.client.get(
            reverse("community:detail", kwargs={"kind": "not-a-pin", "key": "x"})
        )
        self.assertEqual(response.status_code, 404)

    def test_signed_out_get_does_not_create_or_rename_subject(self):
        fake_key = "zz-tester-probe|none|00000"
        url = reverse("community:detail", kwargs={"kind": GROCERY, "key": fake_key})
        response = self.client.get(
            url,
            {
                "name": "Renamed By Anyone (signed out)",
                "address": "Anywhere",
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["name"], "")
        self.assertEqual(payload["address"], "")
        self.assertFalse(
            CommunitySubject.objects.filter(kind=GROCERY, key=fake_key).exists()
        )

        # Existing subject must not be renamed via GET either.
        CommunitySubject.objects.create(
            kind=self.kind, key=self.key, name="Joe's Pizza", address="1 Main St"
        )
        renamed = self.client.get(
            self._detail(),
            {"name": "Hacked Name", "address": "Nowhere"},
        )
        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(renamed.json()["name"], "Joe's Pizza")
        subject = CommunitySubject.objects.get(kind=self.kind, key=self.key)
        self.assertEqual(subject.name, "Joe's Pizza")
        self.assertEqual(subject.address, "1 Main St")

    def test_authenticated_post_does_not_rename_existing_subject(self):
        CommunitySubject.objects.create(
            kind=self.kind, key=self.key, name="Joe's Pizza", address="1 Main St"
        )
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("community:rate", kwargs={"kind": self.kind, "key": self.key}),
            {
                "rating": "5",
                "name": "Hacked Name",
                "address": "Nowhere",
            },
        )
        self.assertEqual(response.status_code, 200)
        subject = CommunitySubject.objects.get(kind=self.kind, key=self.key)
        self.assertEqual(subject.name, "Joe's Pizza")
        self.assertEqual(subject.address, "1 Main St")

    def test_market_and_grocery_google_payload(self):
        market_key = farmers_market_key(2026, "Union Square", "E 17th St")
        grocery_key_value = grocery_key("Healthy Corner", "100 Main St", "11201")
        PlaceEnrichment.objects.create(
            kind=FARMERS_MARKET,
            key=market_key,
            display_name="Union Square Greenmarket",
            rating=4.2,
            user_rating_count=50,
        )
        store = PlaceEnrichment.objects.create(
            kind=GROCERY,
            key=grocery_key_value,
            display_name="Healthy Corner",
            rating=4.0,
            user_rating_count=12,
        )
        PlaceReview.objects.create(
            place=store,
            author_name="Alex",
            rating=4,
            text="Fresh produce.",
        )

        market = self.client.get(
            reverse(
                "community:detail",
                kwargs={"kind": FARMERS_MARKET, "key": market_key},
            ),
            {"name": "Union Square"},
        )
        self.assertEqual(market.status_code, 200)
        self.assertEqual(market.json()["google"]["rating"], 4.2)
        self.assertEqual(market.json()["google"]["reviews"], [])

        grocery = self.client.get(
            reverse(
                "community:detail",
                kwargs={"kind": GROCERY, "key": grocery_key_value},
            ),
            {"name": "Healthy Corner"},
        )
        self.assertEqual(grocery.status_code, 200)
        self.assertEqual(
            grocery.json()["google"]["reviews"][0]["text"], "Fresh produce."
        )
