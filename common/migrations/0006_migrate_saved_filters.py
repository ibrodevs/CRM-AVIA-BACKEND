from django.db import migrations


def migrate_presets(apps, schema_editor):
    Setting = apps.get_model("common", "WorkspaceSetting")
    Preset = apps.get_model("common", "SavedFilter")
    Role = apps.get_model("accounts", "Role")
    Permission = apps.get_model("accounts", "RolePermission")
    alias = schema_editor.connection.alias
    for setting in (
        Setting.objects.using(alias).filter(owner__isnull=False).select_related("owner").iterator()
    ):
        if setting.owner.tenant_id != setting.tenant_id:
            continue
        namespace = (
            "tasks"
            if setting.namespace == "task-filters"
            else setting.namespace.removeprefix("registry-filters-")
            if setting.namespace.startswith("registry-filters-")
            else None
        )
        if not namespace or not isinstance(setting.value, dict):
            continue
        items = setting.value.get("items", [])
        if not isinstance(items, list):
            continue
        for item in items:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("name"), str)
                or not isinstance(item.get("filters"), dict)
            ):
                continue
            name = item["name"].strip()[:100]
            if name:
                Preset.objects.using(alias).get_or_create(
                    tenant_id=setting.tenant_id,
                    namespace=namespace,
                    scope="personal",
                    owner_id=setting.owner_id,
                    name=name,
                    defaults={"filters": item["filters"], "created_by_id": setting.owner_id},
                )
    for role in Role.objects.using(alias).filter(code="admin").iterator():
        for code in ("filters.manage_department", "filters.manage_organization"):
            Permission.objects.using(alias).get_or_create(role_id=role.pk, permission_code=code)


class Migration(migrations.Migration):
    dependencies = [("common", "0005_client_decisions")]
    operations = [migrations.RunPython(migrate_presets, migrations.RunPython.noop)]
