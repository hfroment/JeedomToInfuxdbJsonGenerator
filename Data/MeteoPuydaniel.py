import json
import os
from typing import Optional
import paho.mqtt.client as mqtt
import requests

ELEVATION_URL = "https://api.open-meteo.com/v1/elevation"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
TIMEOUT = 10


def get_elevation_api(lat: float, lon: float) -> float:
    resp = requests.get(
        ELEVATION_URL,
        params={"latitude": lat, "longitude": lon},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    elevations = resp.json().get("elevation", [])
    if not elevations:
        raise ValueError("Réponse sans altitude exploitable.")
    return float(elevations[0])


def get_forecast_data(lat: float, lon: float) -> dict:
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": (
            "temperature_2m,"
            "relative_humidity_2m,"
            "precipitation,"
            "rain,"
            "showers,"
            "wind_speed_10m,"
            "wind_gusts_10m,"
            "cloud_cover,"
            "pressure_msl,"
            "surface_pressure",
            "wind_direction_10m"
        ),
        "timezone": "Europe/Paris",
    }
    resp = requests.get(FORECAST_URL, params=params, timeout=TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def publish_mqtt_current(
    current: dict,
    broker_host: str,
    broker_port: int,
    topic: str,
    username: Optional[str] = None,
    password: Optional[str] = None,
    retain: bool = True,
    qos: int = 1,
) -> None:
    payload = json.dumps(current, ensure_ascii=False)

    callback_api_version = getattr(mqtt, "CallbackAPIVersion", None)
    if callback_api_version is not None:
        client = mqtt.Client(callback_api_version=callback_api_version.VERSION2)
    else:
        client = mqtt.Client()

    if username:
        client.username_pw_set(username=username, password=password)

    client.connect(broker_host, broker_port, keepalive=30)
    client.loop_start()
    try:
        info = client.publish(topic, payload=payload, qos=qos, retain=retain)
        info.wait_for_publish(timeout=10.0)
        if not info.is_published():
            raise TimeoutError("Publication MQTT non confirmée dans le délai imparti.")
    finally:
        client.loop_stop()
        client.disconnect()



def run_combined_report(lat: float, lon: float, true_elevation_m: float) -> None:
    dem_elev = get_elevation_api(lat, lon)
    forecast = get_forecast_data(lat, lon)

    current = forecast.get("current", {})
    forecast_elev_raw = forecast.get("elevation")
    forecast_elev: Optional[float] = (
        float(forecast_elev_raw) if forecast_elev_raw is not None else None
    )

    diff_dem_real = dem_elev - true_elevation_m
    temp_offset_c = -(diff_dem_real / 100.0) * 0.65

    pressure_msl = current.get("pressure_msl")
    surface_pressure = current.get("surface_pressure")

    print("=== ALTITUDE & ÉCARTS ===")
    print(f"Coordonnées           : {lat:.6f}, {lon:.6f}")
    print(f"Altitude réelle       : {true_elevation_m:.1f} m")
    print(f"Altitude /v1/elevation : {dem_elev:.1f} m (écart vs réelle : {diff_dem_real:+.1f} m)")
    if forecast_elev is not None:
        print(
            f"Altitude /v1/forecast  : {forecast_elev:.1f} m "
            f"(écart vs /v1/elevation : {forecast_elev - dem_elev:+.1f} m)"
        )
    print(f"Impact temp. approx.  : {temp_offset_c:+.2f} °C (repère 0,65 °C / 100 m)")

    print("\n=== MÉTÉO COURANTE ===")
    print(f"Horodatage            : {current.get('time')}")
    print(f"Température (°C)      : {current.get('temperature_2m')}")
    print(f"Humidité (%)          : {current.get('relative_humidity_2m')}")
    print(f"Précipitations (mm)   : {current.get('precipitation')}")
    print(f"Pluie / Averses (mm)  : {current.get('rain')} / {current.get('showers')}")
    print(f"Vent moyen 10m (km/h) : {current.get('wind_speed_10m')}")
    print(f"Rafales 10m (km/h)    : {current.get('wind_gusts_10m')}")
    print(f"Nébulosité (%)        : {current.get('cloud_cover')}")
    print(f"Pression MSL (hPa)    : {pressure_msl}")
    print(f"Pression poste (hPa)  : {surface_pressure}")
    if pressure_msl is not None and surface_pressure is not None:
        print(f"Écart MSL - poste     : {float(pressure_msl) - float(surface_pressure):+.1f} hPa")

    mqtt_host = os.getenv("MQTT_HOST", "192.168.1.166")
    mqtt_port = int(os.getenv("MQTT_PORT", "1883"))
    mqtt_topic = os.getenv("MQTT_TOPIC", "meteo/puydaniel/current")
    mqtt_user = os.getenv("MQTT_USER")
    mqtt_pass = os.getenv("MQTT_PASS")

    publish_mqtt_current(
        current=current,
        broker_host=mqtt_host,
        broker_port=mqtt_port,
        topic=mqtt_topic,
        #username=mqtt_user,
        #password=mqtt_pass,
        retain=True,
        qos=1,
    )
    print(f"\nMQTT publié sur {mqtt_host}:{mqtt_port} -> {mqtt_topic}")


if __name__ == "__main__":
    LAT = 43.337000
    LON = 1.433000
    TRUE_ELEVATION_M = 250.0

    try:
        run_combined_report(LAT, LON, TRUE_ELEVATION_M)
    except Exception as exc:
        print(f"Erreur : {exc}")
