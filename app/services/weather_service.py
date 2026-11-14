from __future__ import annotations

from collections import OrderedDict
from datetime import UTC, date, datetime
from threading import Lock
from time import monotonic

import httpx

from app.config import settings
from app.schemas import WeatherDailyRead, WeatherForecastRead, WeatherWarningRead


class WeatherServiceError(RuntimeError):
    pass


_WARNING_TEXT: dict[str, dict[str, tuple[str, str]]] = {
    "frost_critical": {
        "ru": ("Заморозок", "Защитите чувствительные растения и проверьте укрытия вечером."),
        "lv": ("Sals", "Aizsargājiet jutīgos augus un vakarā pārbaudiet segumus."),
        "en": ("Frost", "Protect sensitive plants and check covers in the evening."),
    },
    "frost_warning": {
        "ru": ("Риск заморозка", "Защитите чувствительные растения и проверьте укрытия вечером."),
        "lv": ("Salu risks", "Aizsargājiet jutīgos augus un vakarā pārbaudiet segumus."),
        "en": ("Frost risk", "Protect sensitive plants and check covers in the evening."),
    },
    "heat": {
        "ru": ("Сильная жара", "Проверьте влажность почвы утром; не поливайте автоматически без проверки."),
        "lv": ("Stiprs karstums", "No rīta pārbaudiet augsnes mitrumu; nelejiet automātiski bez pārbaudes."),
        "en": ("Extreme heat", "Check soil moisture in the morning; do not water automatically without checking."),
    },
    "heavy_rain": {
        "ru": ("Сильные осадки", "Проверьте дренаж и отложите полив и обработки до уточнения условий."),
        "lv": ("Stipri nokrišņi", "Pārbaudiet drenāžu un atlieciet laistīšanu un apstrādes līdz apstākļu precizēšanai."),
        "en": ("Heavy precipitation", "Check drainage and postpone watering and treatments until conditions are confirmed."),
    },
    "strong_wind": {
        "ru": ("Сильный ветер", "Закрепите опоры, контейнеры и лёгкие укрытия."),
        "lv": ("Stiprs vējš", "Nostipriniet balstus, konteinerus un vieglos segumus."),
        "en": ("Strong wind", "Secure supports, containers, and lightweight covers."),
    },
    "snow": {
        "ru": ("Снег", "Проверьте укрытия и осторожно снимайте тяжёлый мокрый снег с ветвей."),
        "lv": ("Sniegs", "Pārbaudiet segumus un uzmanīgi noņemiet smago slapjo sniegu no zariem."),
        "en": ("Snow", "Check covers and carefully remove heavy wet snow from branches."),
    },
    "irrigation_check": {
        "ru": ("Проверить потребность в поливе", "Проверьте влажность почвы у корней; прогноз сам по себе не означает необходимость полива."),
        "lv": ("Pārbaudīt laistīšanas nepieciešamību", "Pārbaudiet augsnes mitrumu pie saknēm; prognoze pati par sevi nenozīmē, ka ir jālaista."),
        "en": ("Check irrigation need", "Check soil moisture at the roots; the forecast alone does not mean watering is required."),
    },
}


class WeatherService:
    GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
    # резервный хост: у api.open-meteo.com бывает недоступен маршрут (ConnectTimeout)
    FORECAST_URLS = (
        "https://api.open-meteo.com/v1/forecast",
        "https://historical-forecast-api.open-meteo.com/v1/forecast",
    )
    DAILY_FIELDS = (
        "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
        "precipitation_probability_max,snowfall_sum,wind_speed_10m_max,"
        "wind_gusts_10m_max,et0_fao_evapotranspiration"
    )
    CACHE_MAX_ENTRIES = 256

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(timeout=settings.weather_timeout_seconds)
        self._cache: OrderedDict[str, tuple[float, WeatherForecastRead]] = OrderedDict()
        self._lock = Lock()

    def get_forecast(self, location: str, language: str = "ru") -> WeatherForecastRead:
        location = location.strip()
        if not 2 <= len(location) <= 160:
            raise WeatherServiceError("Укажите корректный населённый пункт")
        language = language if language in {"ru", "lv", "en"} else "en"
        key = f"{language}:{location.casefold()}"
        now = monotonic()
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                expires_at, forecast = cached
                if expires_at > now:
                    self._cache.move_to_end(key)
                    return forecast.model_copy(deep=True)
                del self._cache[key]

        try:
            place = self._geocode(location, language)
            forecast = self._forecast(place, language)
        except WeatherServiceError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise WeatherServiceError("Погодный сервис временно недоступен") from exc

        self._remember(key, forecast, now)
        return forecast.model_copy(deep=True)

    def _remember(self, key: str, forecast: WeatherForecastRead, now: float) -> None:
        with self._lock:
            self._cache[key] = (now + settings.weather_cache_seconds, forecast)
            self._cache.move_to_end(key)
            expired = [
                item for item, (expires_at, _) in self._cache.items() if expires_at <= now
            ]
            for item in expired:
                del self._cache[item]
            while len(self._cache) > self.CACHE_MAX_ENTRIES:
                self._cache.popitem(last=False)

    def _geocode(self, location: str, language: str) -> dict:
        response = self._client.get(
            self.GEOCODING_URL,
            params={"name": location, "count": 1, "language": language, "format": "json"},
        )
        response.raise_for_status()
        results = response.json().get("results") or []
        if not results:
            raise WeatherServiceError("Населённый пункт не найден")
        place = results[0]
        if "latitude" not in place or "longitude" not in place:
            raise WeatherServiceError("Погодный сервис вернул неполные координаты")
        return place

    def _forecast(self, place: dict, language: str) -> WeatherForecastRead:
        params = {
            "latitude": place["latitude"],
            "longitude": place["longitude"],
            "daily": self.DAILY_FIELDS,
            "timezone": "auto",
            "forecast_days": settings.weather_forecast_days,
        }
        payload: dict | None = None
        last_error: httpx.HTTPError = httpx.TransportError("Погодный сервис недоступен")
        for url in self.FORECAST_URLS:
            try:
                response = self._client.get(url, params=params)
                response.raise_for_status()
                payload = response.json()
                break
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_error = exc
        if payload is None:
            raise last_error
        daily_payload = payload.get("daily") or {}
        times = daily_payload.get("time") or []
        if not times:
            raise WeatherServiceError("Погодный сервис не вернул прогноз")

        def value(field: str, index: int, default=None):
            values = daily_payload.get(field) or []
            return values[index] if index < len(values) and values[index] is not None else default

        daily: list[WeatherDailyRead] = []
        for index, raw_date in enumerate(times):
            minimum = value("temperature_2m_min", index)
            maximum = value("temperature_2m_max", index)
            if minimum is None or maximum is None:
                raise WeatherServiceError("Погодный сервис вернул неполные температуры")
            daily.append(WeatherDailyRead(
                date=date.fromisoformat(raw_date),
                weather_code=value("weather_code", index),
                temperature_min_c=minimum,
                temperature_max_c=maximum,
                precipitation_mm=value("precipitation_sum", index, 0),
                precipitation_probability_percent=value("precipitation_probability_max", index),
                snowfall_cm=value("snowfall_sum", index, 0),
                wind_speed_max_kmh=value("wind_speed_10m_max", index, 0),
                wind_gusts_max_kmh=value("wind_gusts_10m_max", index),
                et0_mm=value("et0_fao_evapotranspiration", index),
            ))

        warnings = [warning for day in daily for warning in self._warnings_for_day(day, language)]
        return WeatherForecastRead(
            location=place.get("name") or "",
            country_code=place.get("country_code"),
            latitude=place["latitude"],
            longitude=place["longitude"],
            timezone=payload.get("timezone") or place.get("timezone") or "UTC",
            fetched_at=datetime.now(UTC),
            daily=daily,
            warnings=warnings,
        )

    @staticmethod
    def _warning_text(kind: str, language: str) -> tuple[str, str]:
        translations = _WARNING_TEXT[kind]
        return translations.get(language, translations["en"])

    @classmethod
    def _warnings_for_day(cls, day: WeatherDailyRead, language: str) -> list[WeatherWarningRead]:
        warnings: list[WeatherWarningRead] = []
        if day.temperature_min_c <= settings.weather_frost_threshold_c:
            critical = day.temperature_min_c <= 0
            title, advice = cls._warning_text("frost_critical" if critical else "frost_warning", language)
            warnings.append(WeatherWarningRead(
                date=day.date,
                kind="frost",
                severity="critical" if critical else "warning",
                title=title,
                advice=advice,
            ))
        if day.temperature_max_c >= settings.weather_heat_threshold_c:
            title, advice = cls._warning_text("heat", language)
            warnings.append(WeatherWarningRead(
                date=day.date,
                kind="heat",
                severity="critical" if day.temperature_max_c >= 35 else "warning",
                title=title,
                advice=advice,
            ))
        if day.precipitation_mm >= settings.weather_heavy_rain_threshold_mm:
            title, advice = cls._warning_text("heavy_rain", language)
            warnings.append(WeatherWarningRead(
                date=day.date,
                kind="heavy_rain",
                severity="critical" if day.precipitation_mm >= 40 else "warning",
                title=title,
                advice=advice,
            ))
        strongest_wind = max(day.wind_speed_max_kmh, day.wind_gusts_max_kmh or 0)
        if strongest_wind >= settings.weather_wind_threshold_kmh:
            title, advice = cls._warning_text("strong_wind", language)
            warnings.append(WeatherWarningRead(
                date=day.date,
                kind="strong_wind",
                severity="critical" if strongest_wind >= 75 else "warning",
                title=title,
                advice=advice,
            ))
        if day.snowfall_cm >= 1:
            title, advice = cls._warning_text("snow", language)
            warnings.append(WeatherWarningRead(
                date=day.date,
                kind="snow",
                severity="warning",
                title=title,
                advice=advice,
            ))
        if day.precipitation_mm <= 0.5 and (day.et0_mm or 0) >= 4 and day.temperature_max_c >= 20:
            title, advice = cls._warning_text("irrigation_check", language)
            warnings.append(WeatherWarningRead(
                date=day.date,
                kind="irrigation_check",
                severity="info",
                title=title,
                advice=advice,
            ))
        return warnings


weather_service = WeatherService()