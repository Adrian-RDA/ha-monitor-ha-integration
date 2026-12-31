# Entwicklung

## Tests

```bash
python3.14 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install --group dev
.venv/bin/python -m pip install --group dev -c "$(.venv/bin/python scripts/ha_constraints.py)"
.venv/bin/pytest
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/python scripts/validate_repository.py
```

Der zweite Installationsschritt gleicht indirekte Pakete wie `habluetooth` an die Versionen an, die das installierte Home-Assistant-Release selbst festlegt. Ohne ihn installiert pip neuere, mit der Testbibliothek inkompatible Versionen.

Die Tests verwenden echte Home-Assistant-Config-Entries, Flows und Sensorplattformen sowie einen simulierten Laravel-Empfänger über HTTPS mit eigener, ausschließlich in Tests vertrauter CA. OS-Aufrufe und Supervisor-Antworten werden simuliert; getestet werden auch Scope/Nenner, Startup, fehlende Berechtigungen, Registry-Zählregeln, alle vier gemeldeten Updates, sieben Kategorien, vollständige/teilweise Erfassung, 4.096 Quellen, Requests über 64 KiB und das 2-MiB-Limit, feste Retry-Inhalte, 404/409, Coalescing, Uhrkorrektur und parallele Heartbeats bei wartender Erfassung bzw. wartendem Monitoring-HTTP. Sie benötigen keinen echten Laravel-Server. CI führt Tests, Ruff, Paketprüfungen sowie die offiziellen hassfest- und HACS-Actions aus.

Geprüfte Home-Assistant-Versionen:

| Version | Wann | Testbibliothek |
| --- | --- | --- |
| 2026.10.4 (Mindestversion) | jeder Push und Pull Request | `pytest-homeassistant-custom-component` 0.13.375 |
| 2026.12.4 (festgelegt in `pyproject.toml`) | jeder Push und Pull Request | `pytest-homeassistant` 2026.12.4 |
| neueste stabile Version und neueste Vorabversion | wöchentlich und auf Knopfdruck (**Actions → Validate → Run workflow**) | `pytest-homeassistant` in der jeweiligen Version |

Am 31.12.2026 liefen die Tests zusätzlich mit 2026.11.0 und der Vorabversion 2027.1.0b0. Schlägt nur der wöchentliche Lauf fehl, hat sich Home Assistant geändert, nicht die Integration. Beim Anheben der festgelegten Version in `pyproject.toml` auch `aiohasupervisor` auf die Version setzen, die `scripts/hassio_requirements.py` ausgibt.

Optionaler Gegencheck gegen den **echten Laravel-Validator** des benachbarten Checkouts (Sail muss bereits laufen):

```bash
HA_MONITOR_LARAVEL_PATH=/pfad/zu/ha-monitor .venv/bin/pytest tests/test_laravel_contract.py
```

Dieser Test bootet Laravel über Sail und validiert nur die erzeugten Payloads mit `MonitoringSnapshotV2Request` und `HealthReportRequest`; er ruft keinen Controller auf, verwendet keine echten Zugangsdaten und schreibt keine Monitoringdaten. Geprüft werden alle nativen Deaktivierungsgründe, der Startup-Snapshot und eine teilweise Sammlung mit 161 Quellen. Health prüft zusätzlich vollständige/ausgewählte Berichte, den ersten echten Bericht nach dem Start, freigegebene Anzeigenamen/Gerätezuordnungen, Größenüberschreitungen und laufende/erfolgreiche/fehlgeschlagene Backups. Ohne die Umgebungsvariable werden diese optionalen Tests übersprungen.

Offizielles hassfest lokal mit Docker:

```bash
docker run --rm -v "$PWD":/github/workspace ghcr.io/home-assistant/hassfest
```

Für die HACS-Action muss das GitHub-Repository veröffentlicht und seine Beschreibung, Issues und Topics eingerichtet sein. Repository-Dateien und CI sind vorbereitet; eine Katalogaufnahme ist ein separater Schritt. Vor Releases müssen beide offiziellen Actions erfolgreich sein. Tag und Manifestversion müssen übereinstimmen.

Manueller Abnahmetest mit einem regulär gültigen HTTPS-Empfänger:

1. Koppeln; Laravel-Versionen und Heartbeat-Zeitpunkte prüfen. Nach etwa 60 Sekunden muss ein weiterer Heartbeat erscheinen.
2. Empfänger kurz abschalten: HA bleibt bedienbar und zeigt Wiederholungsversuche. Nach Wiederherstellung muss der Puffer abgebaut werden.
3. Token in Laravel widerrufen: keine weiteren Uploadversuche; in HA mit einem neuen Code erneut authentifizieren.
4. Übertragung pausieren und fortsetzen. HA neu starten und Integration neu laden; jeweils frische Heartbeats ohne erneute Codeeingabe prüfen.
5. Monitoring aktivieren, Ressourcen und Update-Quellen wählen. Aktuelle Werte, Scopes sowie Core-/OS-Priorität im Backend prüfen. Lokale Sensoren bei Bedarf aktivieren und mit derselben Beobachtung vergleichen.
6. Core, Shelly, Immich und Proxmox: alle vier angebotenen Updates einschließlich Rohversionen und Installationsfähigkeit in Laravel prüfen. Eine zusätzlich ausgewählte Quelle deaktivieren: v2 muss `partial` und weiterhin die vier gültigen Angebote zeigen. Teil-Anzahlen als Untergrenze prüfen. Container-/Core-Installationen auf ihre tatsächlich sichtbaren Messbereiche prüfen.
7. Integration deaktivieren/entfernen: keine weiteren Uploads oder Erfassungsaufgaben. Serverseitigen Widerruf bei Bedarf separat ausführen.

## Architektur

Ausführlicher auf Englisch: [HA_INTEGRATION.md](HA_INTEGRATION.md).

`collectors.py` erfasst Ressourcen und Inventarsummen; `updates.py` hält das lokale Update-Inventar und die v2-Projektion. Datei-/OS-Zugriffe laufen ausschließlich über `hass.async_add_executor_job`. `monitoring.py` hält einen gemeinsamen `DataUpdateCoordinator` als Datenstand für Sensoren; ein eigener HA-Intervalltimer startet alle 60 Sekunden höchstens eine Erfassung, unabhängig von aktiviertem Entitätspolling oder lokalen Sensoren; einzelne Collector-Fehler ersetzen Werte durch Verfügbarkeitszustände. Keine per-Entity-Taskflut, keine Backend-Aufrufe beim Sammeln.

`health_collectors.py` erfasst die vier Health-Bereiche ohne Transport; `health.py` hält die HA-Startfreigabe, einen unabhängigen Fünf-Minuten-Timer und Health-v1-Uploader mit separatem Zustand. `health_history.py` bewahrt ausschließlich bestätigte lokale Backup-Metadaten auf und speist keine historischen Werte in aktuelle Reports ein.

`security_collectors.py` und `security.py` erfassen und übertragen die freigegebenen Security-Bereiche, `connection_observer.py` und `connections.py` die Internetverbindungen. Beide verwenden denselben begrenzten Uploader wie Health, mit eigenem Zustand. `repair_texts.py` liefert die Texte offener Reparaturen. `remote.py`, `tunnel.py` und `tickets.py` bilden den Fernzugriff.

`sender.py` bleibt der eigenständige Heartbeat-Worker im Runtime-Objekt `entry.runtime_data`. Daran hängt der lokale Monitoring-Coordinator mit einem separaten Uploader. Die Aufgaben warten nicht aufeinander. `client.py` teilt verifiziertes HTTPS, Authentifizierung und Bestätigungsvalidierung zwischen beiden dokumentierten Endpunkten. Plattformen lesen den gemeinsamen Datenstand. Unload beendet Timer, Listener und Entry-gebundene Hintergrundaufgaben; ein bereits im Betriebssystem laufender Executor-Aufruf kann durch Python nicht zwangsweise beendet werden.

Die Implementierung nutzt öffentliche HA-APIs und psutil, orientiert an [System Monitor](https://github.com/home-assistant/core/blob/2026.11.0/homeassistant/components/systemmonitor/coordinator.py), [Supervisor-Update-Entitäten](https://github.com/home-assistant/core/blob/2026.11.0/homeassistant/components/hassio/update.py), [HA Async-Richtlinien](https://contributors.home-assistant.io/core/internals/asyncio/) und [DataUpdateCoordinator](https://contributors.home-assistant.io/core/integrations/fetching-data/). Es wurde kein HA-Quellcode übernommen. Die verwendete Bibliothek [psutil](https://github.com/giampaolo/psutil/blob/master/LICENSE) steht unter BSD-3-Clause; sie wird als Abhängigkeit eingebunden, nicht vendort.

Weitere Grundlagen: [HA Config Entries](https://contributors.home-assistant.io/core/integrations/config-entries/), [Reauthentifizierung](https://contributors.home-assistant.io/core/integrations/reauth-reconfigure/), [offizielle Validierung](https://contributors.home-assistant.io/marketplace/reference/validation/).
