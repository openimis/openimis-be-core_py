# Joins the two branches of the core migration graph that develop received
# from parallel work: 0039_notification (in-app notifications, #497) and
# 0039_token_revocation -> 0040_login_revocation (JWT revocation, #513).
# Both depend only on 0038_rightpermission and touch different tables, so the
# merge carries no operations.

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0039_notification"),
        ("core", "0040_login_revocation"),
    ]

    operations = []
