from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("community", "0013_restaurant_photo_checked_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="userrating",
            name="review_comment",
            field=models.OneToOneField(
                blank=True,
                null=True,
                on_delete=models.SET_NULL,
                related_name="+",
                to="community.usercomment",
            ),
        ),
    ]
