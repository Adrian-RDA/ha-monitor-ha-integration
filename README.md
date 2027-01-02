# HA Monitor – Home-Assistant-Integration

<img src="custom_components/ha_monitor_agent/brand/icon.png" alt="HA Monitor" width="96">

[![Validate](https://github.com/Adrian-RDA/ha-monitor-ha-integration/actions/workflows/validate.yaml/badge.svg)](https://github.com/Adrian-RDA/ha-monitor-ha-integration/actions/workflows/validate.yaml)

Diese Integration meldet den Zustand einer Home-Assistant-Installation an einen selbst betriebenen HA-Monitor-Server. Dort lassen sich mehrere Installationen an einer Stelle überwachen.

Die Integration baut alle Verbindungen selbst auf. Home Assistant braucht dafür keinen offenen Port, und der Server erhält kein Zugriffstoken für Home Assistant. Ist der Server nicht erreichbar, läuft Home Assistant normal weiter.

**Ohne den HA-Monitor-Server hat die Integration keine Funktion.** Der Server ist eine eigene Anwendung und nicht Teil dieses Repositorys.

## Was übertragen wird

Nach der Einrichtung sendet die Integration nur einen Heartbeat pro Minute: Kennung der Instanz, Zeitpunkte und die Versionen von Home Assistant und Integration. Alles Weitere wird in den Optionen freigegeben.

| Bereich | Inhalt | Takt |
| --- | --- | --- |
| Monitoring | CPU, RAM, Datenträger, Anzahl der Entitäten, Geräte, Automationen, Szenen und Integrationen, verfügbare Updates | 1 Minute |
| Health | Reparaturen, fehlerhafte Integrationen, nicht verfügbare Entitäten, Status der Backups | 5 Minuten |
| Security | fehlgeschlagene Anmeldungen, IP-Sperren, langlebige Tokens, Benutzer und MFA, unsichere Einstellungen | 5 Minuten |
| Internetverbindungen | Ziele, zu denen Home Assistant Core Verbindungen aufbaut | 5 Minuten |
| Patch-Management | angebotene Updates der freigegebenen Kategorien, Ergebnis der Installationen | 1 Minute |
| Aktionen | Ergebnis von Backup, Neustart und Neuladen, dafür Liste der Integrationen | 1 Minute |
| Fernzugriff (Prototyp) | Weboberfläche dieses Home Assistant aus dem Monitor öffnen | bei Bedarf |

Zugangsdaten, Logs, Backup-Inhalte und beliebige Entitätszustände werden nicht übertragen. Für den Fernzugriff gilt das nicht: Dort läuft die geöffnete Weboberfläche samt Anmeldung über das Relay.

## Voraussetzungen

- Home Assistant 2026.10.4 oder neuer
- HA-Monitor-Server, von Home Assistant aus per HTTPS mit gültigem Zertifikat erreichbar

## Installation

### Marketplace (ab Home Assistant 2026.11)

1. **Einstellungen → Marketplace** öffnen. Beim ersten Mal den Hinweis zu Community-Inhalten bestätigen.
2. Oben rechts **Über Link hinzufügen** wählen und `https://github.com/Adrian-RDA/ha-monitor-ha-integration` eintragen. Für eigene Repositorys verlangt Home Assistant einmalig eine Verbindung mit einem GitHub-Konto.
3. **HA Monitor** in der Liste öffnen und installieren.

### HACS (Home Assistant 2026.10)

1. In HACS unter **Benutzerdefinierte Repositories** dieselbe Adresse mit dem Typ **Integration** hinzufügen.
2. **HA Monitor** herunterladen und Home Assistant neu starten.

### Von Hand

Den Ordner `custom_components/ha_monitor_agent` nach `<Konfiguration>/custom_components/ha_monitor_agent` kopieren und Home Assistant neu starten.

## Einrichten

1. Im HA Monitor die Instanz öffnen und einen Kopplungscode erzeugen. Er gilt zehn Minuten und nur einmal. Eine bereits gekoppelte Integration verliert dabei sofort ihren Zugang.
2. In Home Assistant **Einstellungen → Geräte & Dienste → Integration hinzufügen → HA Monitor** wählen.
3. Adresse des Servers, zum Beispiel `https://monitor.example.org`, und Kopplungscode eingeben.
4. Prüfen, ob der Sensor **Übertragungsstatus** „Online“ zeigt.
5. Unter **Konfigurieren** die gewünschten Bereiche freigeben.

## Optionen

Alle Optionen stehen unter **Konfigurieren**. Eine Änderung lädt die Integration neu.

### Übertragung und Monitoring

| Option | Standard | Wirkung |
| --- | --- | --- |
| Übertragung aktivieren | an | Ausgeschaltet pausieren alle Berichte und der Fernzugriff. Der Server zeigt die Instanz dann nach etwa drei Minuten als veraltet. |
| Monitoring-Snapshots übertragen | aus | Ressourcen, Anzahlen und Updates |
| Ressourcen zur Übertragung | alle | CPU, RAM und Datenträger einzeln wählbar |
| Alle gefundenen Update-Quellen übertragen | an | Mit Namen, Versionen und Gerät. Ausgeschaltet nur Core, OS und ausgewählte Quellen. |
| Supervisor Core-/OS-Updates erfassen | an | Updates von Home Assistant Core und OS |
| Zusätzliche Update-Quellen zur Übertragung | keine | Auswahl, wenn nicht alle Quellen übertragen werden |
| Alle Update-Quellen lokal erfassen | an | Zählt auch nicht übertragene Updates im lokalen Sensor |

Diese Optionen melden Updates nur. Installiert wird ausschließlich mit der Freigabe unter [Patch-Management](#patch-management).

### Health

| Option | Standard | Wirkung |
| --- | --- | --- |
| Health-v1-Erfassung und -Übertragung aktivieren | aus | Schaltet die folgenden Bereiche ein |
| Health-Bereiche | alle | Reparaturen, Integrationsprobleme, nicht verfügbare Entitäten, nativer Backup-Status |
| Alle aktivierten nicht verfügbaren Entitäten übertragen | aus | Ohne diese Option zählen nur ausgewählte Entitäten |
| Entitätsauswahl für Nichtverfügbarkeitsmeldungen | keine | Einzelne Entitäten |
| Entitäten lokalen Geräte-IDs zuordnen | aus | Nötig, um im Monitor nach Gerät zu gruppieren oder zu ignorieren |
| Integrations-, Entitäts- und Gerätenamen übertragen | aus | Ohne diese Option erscheinen nur technische Kennungen |
| Reparaturtitel und -beschreibungen übertragen | aus | Texte offener Reparaturen. Internetadressen werden entfernt. |

Der Backup-Status bleibt nach einem Neustart unbekannt, bis Home Assistant ein Backup vollständig ausgeführt hat.

### Security

| Option | Standard | Wirkung |
| --- | --- | --- |
| Security-Bereiche | keine | Jeder Bereich wird einzeln freigegeben |
| Benutzer- und Tokennamen übertragen | aus | Ohne diese Option erscheinen pseudonyme Kennungen |

- **Fehlgeschlagene Anmeldungen** enthalten Quell-IP, Minute und Anzahl. Home Assistant meldet auch Anfragen mit abgelaufenem Token als fehlgeschlagen.
- **IP-Sperren** gibt es nur, wenn sie in Home Assistant eingeschaltet sind.
- **Letzte Nutzung von Tokens** ist erst ab Home Assistant 2026.12 bekannt.
- Tokens selbst, Header und aufgerufene Adressen werden nie übertragen.

### Internetverbindungen

**Ausgehende Internetverbindungen erfassen und übertragen** ist standardmäßig aus. Gemeldet werden Hostname, IP-Adressen, Port, verursachende Integration, Anzahl und Zeitpunkte.

- Ziele im lokalen Netz, URLs und Inhalte werden nie erfasst. Hostnamen können Kontokennungen enthalten, zum Beispiel eine persönliche Cloud-Adresse.
- Verbindungen von Add-ons, eigenen Prozessen wie `ffmpeg` und über UDP sind nicht sichtbar.
- Die Erfassung nutzt einen Python-Audit-Hook. Nach dem Ausschalten bleibt er bis zum nächsten Neustart ohne Funktion geladen.

### Patch-Management

| Option | Standard | Wirkung |
| --- | --- | --- |
| Updates auf Anforderung des Monitors installieren | keine Kategorie | Der Monitor darf Updates der gewählten Kategorien starten: Core, Betriebssystem, Apps, HACS und Marketplace, Gerätefirmware, Sonstige |
| Dabei auch große und unklare Versionssprünge erlauben | aus | Ohne diesen Haken bleiben neue Monatsversionen von Home Assistant, Sprünge wie 2.4 auf 3.0 und nicht vergleichbare Versionen gesperrt |
| Home Assistant danach neu starten dürfen | aus | Der Monitor darf Home Assistant neu starten, aber nur, wenn ein installiertes Update darauf wartet |

Aufträge holt die Integration einmal pro Minute ab. Ist auf dem Server das Relay eingerichtet, hält sie dafür zusätzlich eine ausgehende Verbindung offen und startet freigegebene Updates innerhalb von Sekunden. Die Weboberfläche lässt sich darüber nur öffnen, wenn auch der Fernzugriff eingeschaltet ist.

Die Integration prüft jeden Auftrag selbst:

- Installiert wird nur genau die Version, die Home Assistant gerade selbst anbietet. Adressen, Dateien oder ältere Versionen kann ein Auftrag nicht enthalten.
- Vorher entsteht ein Backup, außer ein höchstens sechs Stunden altes ist vorhanden. Schlägt es fehl, wird nichts installiert. Für HACS, Marketplace, Firmware und Sonstige müssen in Home Assistant automatische Backups eingerichtet sein.
- Es läuft immer nur ein Update, und höchstens zehn starten in 24 Stunden.
- Core- und Betriebssystem-Updates starten Home Assistant neu. Nach Updates aus HACS oder dem Marketplace ist oft ein Neustart nötig. Ohne die eigene Freigabe dafür weist der Monitor nur darauf hin.
- Vor einer neuen Monatsversion von Home Assistant lädt die Integration die öffentliche Liste der Breaking Changes von GitHub. An den Monitor gehen nur Einträge zu genutzten Integrationen und solche ohne Bezug zu einer Integration.

Alle Kategorien abwählen stoppt alles, was noch nicht begonnen hat. Ein automatisches Zurückrollen gibt es nicht. Home Assistant OS kann Korrekturversionen von Core auch selbst automatisch installieren; nur einen der beiden Wege nutzen.

### Aktionen

**Diese Aktionen auf Anforderung des Monitors ausführen** ist standardmäßig leer. Jede Aktion wird einzeln erlaubt, unabhängig vom Patch-Management:

- **Backup starten:** erstellt immer ein neues, vollständiges Backup nach den Backup-Einstellungen von Home Assistant.
- **Home Assistant neu starten:** jederzeit, nicht nur nach Updates. Home Assistant prüft vorher die Konfiguration.
- **Einzelne Integrationen neu laden:** überträgt dafür Kennung und Domain der eingerichteten Integrationen, Namen nur mit der Namensfreigabe.

Während eines Backups oder Updates startet keine Aktion, und höchstens 30 starten in 24 Stunden. Andere Aktionen kann der Monitor nicht auslösen.

### Fernzugriff (Prototyp)

**Fernzugriff auf die Weboberfläche über den Monitor erlauben** ist standardmäßig aus. Eingeschaltet hält die Integration eine ausgehende Verbindung zum Relay des Servers offen. Berechtigte Benutzer des Monitors können darüber die Weboberfläche öffnen. Die Anmeldung mit einem Home-Assistant-Benutzer bleibt nötig, und eine Sitzung endet nach 30 Minuten.

- Der Server muss für den Fernzugriff eingerichtet sein.
- In den HTTP-Einstellungen von Home Assistant muss X-Forwarded-For eingeschaltet und `127.0.0.1` als vertrauenswürdiger Proxy eingetragen sein.
- Ein eigenes TLS-Zertifikat in Home Assistant und die Anmeldung über vertrauenswürdige Netzwerke werden nicht unterstützt.
- Ausschalten trennt alle Sitzungen sofort.

> [!WARNING]
> Das Relay entschlüsselt den Datenverkehr und könnte ihn mitlesen oder verändern. Den Fernzugriff nur mit einem selbst betriebenen Relay im eigenen Netz verwenden.

## Sensoren

| Sensor | Anfangs aktiv |
| --- | --- |
| Übertragungsstatus, Letzter bestätigter Heartbeat, Ausstehende Heartbeats | ja |
| CPU-Auslastung, RAM-Auslastung, HA-Datenpartition belegt | nein |
| Entitäten, Geräte, Automationen, Szenen, Integrationen | nein |
| Verfügbare Updates | nein |

Die Sensoren zeigen lokale Werte, auch wenn deren Übertragung ausgeschaltet ist. CPU und RAM beziehen sich auf das System, das Home Assistant sieht, nicht auf den Home-Assistant-Prozess. Das gilt auch in einem Container.

## Aktualisieren

Zuerst den HA-Monitor-Server aktualisieren, dann die Integration, danach Home Assistant neu starten. Einem älteren Server können Schnittstellen für neue Bereiche fehlen; dann stoppt nur deren Übertragung.

## Fehler beheben

Ursachen gestoppter Übertragungen stehen unter **Einstellungen → System → Reparaturen**. Die herunterladbare Diagnose der Integration enthält keine Zugangsdaten.

| Anzeige | Bedeutung und Lösung |
| --- | --- |
| Erneuter Versuch | Server nicht erreichbar oder überlastet. Die Integration versucht es von selbst weiter, mit wachsenden Pausen bis 15 Minuten oder so lange, wie der Server vorgibt. |
| Authentifizierung erforderlich | Zugang widerrufen. Im Monitor einen neuen Kopplungscode für dieselbe Instanz erzeugen und in Home Assistant eingeben. |
| Übertragung gestoppt | Zertifikat, Adresse, Reverse Proxy oder Serverversion passt nicht. Ursache beheben und die Integration neu laden. |
| Pausiert | „Übertragung aktivieren“ ist ausgeschaltet. |
| Update-Übertragung eingeschränkt, Update-Quellen nicht erreichbar | Einzelne Update-Entitäten sind nicht verfügbar oder nicht freigegeben. Alle übrigen Updates werden weiter gemeldet. |

Eine neue Serveradresse lässt sich über **Neu konfigurieren** mit einem neuen Kopplungscode eintragen. Nicht bestätigte Heartbeats gehen bei einem Neustart verloren.

## Entfernen

Den Eintrag unter **Geräte & Dienste** löschen, danach die Integration im Marketplace oder in HACS deinstallieren. Im Monitor zusätzlich die Kopplung widerrufen. Der Zugang liegt unverschlüsselt in der Konfiguration von Home Assistant und kann deshalb auch in Backups stehen.

## Dokumentation

| Datei | Inhalt |
| --- | --- |
| [OPERATION.md](docs/OPERATION.md) | Messwerte, Übertragung, Grenzen und Fehlerverhalten im Detail |
| [UPDATE_COLLECTION.md](docs/UPDATE_COLLECTION.md) | Erfassung von Updates |
| [HEALTH_COLLECTION.md](docs/HEALTH_COLLECTION.md) | Reparaturen, Integrationen, Entitäten und Backups (englisch) |
| [SECURITY_COLLECTION.md](docs/SECURITY_COLLECTION.md) | Sicherheitsdaten (englisch) |
| [CONNECTION_COLLECTION.md](docs/CONNECTION_COLLECTION.md) | Internetverbindungen und gemessene Last (englisch) |
| [PATCH_MANAGEMENT.md](docs/PATCH_MANAGEMENT.md) | Ablauf und Prüfungen beim Patch-Management (englisch) |
| [REMOTE_ACCESS.md](docs/REMOTE_ACCESS.md) | Fernzugriff (englisch) |
| [PROTOCOL.md](docs/PROTOCOL.md) | Schnittstelle zum Server (englisch) |
| [HA_INTEGRATION.md](docs/HA_INTEGRATION.md) | Aufbau der Integration (englisch) |
| [DEVELOPMENT.md](docs/DEVELOPMENT.md) | Tests, geprüfte Home-Assistant-Versionen und Architektur |

Fehler und Wünsche bitte als [Issue](https://github.com/Adrian-RDA/ha-monitor-ha-integration/issues) melden, ohne Zugangsdaten und private Adressen.

## Lizenz

[MIT](LICENSE)
