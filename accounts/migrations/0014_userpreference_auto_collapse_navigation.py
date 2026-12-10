from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0013_client_decisions")]
    operations = [migrations.AddField(model_name="userpreference", name="auto_collapse_navigation", field=models.BooleanField(default=True))]
