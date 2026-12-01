import re
import unicodedata

from django.db import connections, migrations


def legacy_name(name):
    name = unicodedata.normalize("NFKD", name or "")
    name = "".join(char for char in name if not unicodedata.combining(char))
    return " ".join(re.findall(r"[a-z0-9]+", name.casefold()))


def legacy_match(name, index):
    key = legacy_name(name)
    if not key:
        return None
    if key in index:
        return index[key]
    prefixes = {
        display
        for chain, display in index.items()
        if chain.startswith(key + " ") or key.startswith(chain + " ")
    }
    if len(prefixes) == 1:
        return prefixes.pop()
    contains = {
        display for chain, display in index.items() if key in chain or chain in key
    }
    return contains.pop() if len(contains) == 1 else None


def invalidate_changed_scores(apps, schema_editor):
    from search.menustat import build_restaurant_index, match_menustat_restaurant_detail

    # Keep the migration record in the same SQLite snapshot as the generated
    # scores. Elastic Beanstalk restores that snapshot from S3 before migrating.
    alias = schema_editor.connection.alias
    restaurant = apps.get_model("community", "Restaurant")
    scores = apps.get_model("community", "HealthScore").objects.using(alias)
    reasons = apps.get_model("community", "ReasonBlurb").objects.using(alias)
    cached_ids = set(scores.values_list("place_id", flat=True))
    cached_ids.update(reasons.values_list("place_id", flat=True))
    if not cached_ids:
        return

    menu_item = apps.get_model("search", "MenuItem")
    # On an existing deploy the two snapshots have already been downloaded.
    # An empty installation may not have migrated the dataset database yet.
    if (
        menu_item._meta.db_table
        not in connections["default"].introspection.table_names()
    ):
        return
    names = list(
        menu_item.objects.using("default")
        .exclude(restaurant="")
        .values_list("restaurant", flat=True)
        .distinct()
    )
    if not names:
        return

    old_index = {}
    for name in names:
        key = legacy_name(name)
        if key:
            old_index.setdefault(key, name)
    new_index = build_restaurant_index(names)
    changed_ids = [
        place_id
        for place_id, name in restaurant.objects.using(alias)
        .values_list("place_id", "name")
        .iterator()
        if place_id in cached_ids
        and legacy_match(name, old_index)
        != match_menustat_restaurant_detail(name, index=new_index)[0]
    ]

    scores.filter(place_id__in=changed_ids).delete()
    reasons.filter(place_id__in=changed_ids).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("community", "0014_repair_restaurant_boroughs"),
        ("search", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(invalidate_changed_scores, migrations.RunPython.noop)
    ]
