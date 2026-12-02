import json
from datetime import timedelta
from urllib.parse import quote
from xml.parsers.expat import ExpatError

import requests
import xmltodict
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

END_DATE_OFFSET_DAYS = 30


def get_next_minute(now=None):
    """Return the start of the next minute (local time) after now,
    e.g. 9:32:15 -> 9:33."""
    now = timezone.localtime(now or timezone.now())
    return now.replace(second=0, microsecond=0) + timedelta(minutes=1)


class IoTDataSource(models.Model):
    source_name = models.CharField(
        max_length=3,
        unique=True,
        verbose_name="Three letter long identifier for the source. "
        "Set the identifier as an argument to the Celery task that fetches the data.",
    )
    source_full_name = models.CharField(max_length=64, null=True)
    is_xml = models.BooleanField(
        default=False, verbose_name="If True, XML data will be converted to JSON."
    )
    url = models.URLField()
    headers = models.JSONField(
        null=True,
        blank=True,
        verbose_name='request headers in JSON format, e.g., {"key1": "value1", "key2": "value2"}',
    )

    def __str__(self):
        return self.source_name

    def get_url(self, now=None):
        """Return the url with the placeholders replaced.

        {start_date}: date of the next minute, e.g. 2.12.2026
        {start_time}: time of the next minute, e.g. 9:33
        {end_date}: date END_DATE_OFFSET_DAYS days after the start date
        """
        url = self.url
        if any(p in url for p in ("{start_date}", "{start_time}", "{end_date}")):
            start = get_next_minute(now)
            end = start + timedelta(days=END_DATE_OFFSET_DAYS)
            url = (
                url.replace("{start_date}", f"{start.day}.{start.month}.{start.year}")
                .replace(
                    "{start_time}", quote(f"{start.hour}:{start.minute:02d}", safe="")
                )
                .replace("{end_date}", f"{end.day}.{end.month}.{end.year}")
            )
        return url

    def clean(self):
        # Test if url exists
        try:
            response = requests.get(self.get_url(), headers=self.headers)
        except requests.exceptions.ConnectionError:
            raise ValidationError(f"The given url {self.url} does not exist.")

        # Test if XML data can be parsed into JSON
        if self.is_xml:
            try:
                xmltodict.parse(response.text)
            except ExpatError as err:
                raise ExpatError(
                    f"Could not parse XML data from the give url {self.url}. {err}"
                )
        else:
            # Test if valid JSON
            try:
                response.json()
            except json.decoder.JSONDecodeError as err:
                raise ValidationError(
                    f"Could not parse the JSON data from the given url {self.url}. {err}"
                )


class IoTData(models.Model):
    created = models.DateTimeField(auto_now_add=True)
    data_source = models.ForeignKey(IoTDataSource, on_delete=models.CASCADE)
    data = models.JSONField(null=True)

    class Meta:
        ordering = ["-created"]
