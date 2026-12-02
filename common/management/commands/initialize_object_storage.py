from django.conf import settings
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Создаёт закрытый S3/MinIO bucket для файлов CRM (без публикации доступа)"

    def handle(self, *args, **options):
        if settings.MEDIA_STORAGE != "s3":
            raise CommandError("Нужна настройка MEDIA_STORAGE=s3")
        from botocore.exceptions import ClientError

        storage = default_storage
        client = storage.connection.meta.client
        try:
            client.head_bucket(Bucket=storage.bucket_name)
        except ClientError as exc:
            if str(exc.response.get("Error", {}).get("Code")) not in {"404", "NoSuchBucket", "NotFound"}:
                raise CommandError("Bucket недоступен: проверьте права и подключение") from exc
            kwargs = {"Bucket": storage.bucket_name}
            if storage.region_name != "us-east-1":
                kwargs["CreateBucketConfiguration"] = {"LocationConstraint": storage.region_name}
            client.create_bucket(**kwargs)
        # Do not modify an existing bucket policy or grant anonymous access.
        self.stdout.write(self.style.SUCCESS("Bucket готов"))
