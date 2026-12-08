# Heizungsalarme: Regeln und Benachrichtigung getrennt einrichten

Die Regeln werden in Grafana serverseitig ausgewertet; ein geöffnetes Dashboard ist nicht nötig. Dieses Modul ergänzt die bestehenden Infrastrukturregeln, ersetzt sie aber nicht. Es steuert die Heizung nicht und installiert keinen zusätzlichen Überwachungsdienst. Telegram-Routing wird nur über einen separaten ausdrücklichen Befehl aktiviert.

## Startprofil

`heating-alerts.example.json` enthält ein generisches, veränderbares Startprofil, keine Herstellergrenzen und keine tatsächlichen Messwerte. Die eigene Konfiguration gehört nach `private/heating-alerts.json`.

| Regel | Bedingung | Startprofil |
|---|---|---|
| `heating-blocked` – Warmwasseranforderung ohne Wärmeerfolg | Warmwasser ausdrücklich aktiv, mindestens 1 K unter aktuellem Soll; Verdichter **und** Inverter ausdrücklich null, Reststillstandszeit null; höchstens 0,5 K Anstieg im vollständigen 15-Minuten-Fenster bei unverändertem Soll | 45 Minuten Bestätigung; `notify`, Versand nach separat aktivierter Route |
| `heating-progress` – Warmwasserladung ohne Fortschritt | Warmwasser über ein vollständiges 90-Minuten-Fenster aktiv, mindestens 3 K unter Soll, höchstens 1 K Gesamtanstieg; auch im aktuellen 15-Minuten-Fenster höchstens 0,5 K Anstieg | weitere 5 Minuten Bestätigung; zunächst **Beobachtung ohne Telegram** |
| `heating-data` – Heizungsüberwachung eingeschränkt | Pflichtfelder oder benötigte Erfassungsmetadaten fehlen, sind veraltet, ungültig oder mehrdeutig | 5 Minuten Bestätigung; `notify`, Versand nach separat aktivierter Route |
| `heating-room` – Raum zu kühl und weiter abkühlend | Im vollständigen 180-Minuten-Fenster durchgehend mindestens 1 °C unter dem unveränderten **ausgelesenen Raumsoll**, zugleich mindestens 0,5 °C Temperaturverlust; keine erneute Erwärmung im jüngsten 30-Minuten-Fenster | zusätzlich 15 Minuten Bestätigung; `notify` |

Die erste Nachricht erfolgt **nicht zwangsläufig 45 Minuten nach einem Verdichterstopp**: Zunächst müssen Zielabstand, Zeitgeber und Temperaturverlauf das Muster ergeben. Bei fast erreichtem Soll kann das später sein. Erst danach läuft die Bestätigungszeit. Ein lange ladender, aber stetig wärmer werdender Speicher soll keinen Fortschrittsalarm verursachen.

Die Regeln decken **ausbleibende Warmwassererwärmung** und mit der optionalen Raumregel **anhaltende deutliche Abkühlung des überwachten Raums** ab. Sie sind keine vollständige Absicherung jeder Raumheizungsstörung. Keine pauschale Diagnose aus Raumtemperatur, fehlender Heizen-Zeile oder separatem Heizenergiezähler: Parallelbetrieb und Kamin können diese Interpretation verfälschen. EVU-Sperren, hydraulische Ursachen und tatsächliche NHZ-Stromversorgung werden nicht eigenständig nachgewiesen. Eine Meldung ist ein Prüfhinweis, kein Nachweis eines bestimmten Bauteildefekts.

## Raumwarnung und automatisch aktueller Sollwert

Die Raumregel verwendet `heatpump.anlage.raumtemperatur.isttemperatur_1` und `heatpump.anlage.raumtemperatur.solltemperatur_1`. Der Sollwert ist **keine feste Zahl in dieser Konfiguration**: Änderungen des von der Regelung gemeldeten Raumsolls werden mit der normalen Geräteabfrage, ungefähr alle fünf Minuten, übernommen. Eine zusätzliche Pflege im Monitoring ist nicht nötig. Bei Sollwertwechsel oder einer Datenlücke muss das vollständige Beobachtungsfenster für einen neuen Alarm erneut gültig werden.

1 K Temperaturdifferenz entspricht 1 °C Unterschied. „Mindestens 1 °C unter Soll“ bedeutet bei 23 °C Soll höchstens 22 °C Ist; bei 22,5 °C Soll höchstens 21,5 °C Ist. Das allein löst **keinen** Raumalarm aus: Der Raum muss über das ganze Fenster zu kühl sein, im selben Fenster genügend abkühlen, im letzten 30-Minuten-Fenster nicht wieder wärmer werden und das Muster anschließend die Bestätigungszeit erfüllen. Dafür werden keine fehlenden Heizen-Zeilen als AUS ausgelegt. Eine gemessene erneute Erwärmung kann das Muster auch dann beenden, wenn im langen Fenster noch ältere Abkühlung liegt; die Entwarnung wartet weiterhin auf die vollständige Erholungsbestätigung.

Dies ist bewusst eine ruhige Ergänzung: Ein dauerhaft etwas zu kühler, aber gleichbleibender oder langsam wärmer werdender Raum löst sie nicht aus. Ebenso kann sehr langsames Auskühlen unterhalb des konfigurierten Rückgangs unbemerkt bleiben. Kamin, Lüften, Sonnenwärme und Gebäudeträgheit beeinflussen den einzigen betrachteten Raumsensor. Die Regel beweist weder einen Bauteildefekt noch eine explizite Heizanforderung der Regelung. Sie ersetzt nicht die Warmwasserwarnung und setzt keine Druckwarnung voraus.

## Datenvertrag und Entwarnung

- Gemeinsame Aktualitäts-/Eindeutigkeitsprüfung aus `scraper/freshness_promql.py`: Vertragsversion 2, genau eine passende Messreihe, gültiges Anwesenheitsmerkmal, Geräte-/Feldalter, endliche Werte und zueinander passende Exportzeitstempel.
- Bei vorhandener, nicht deaktivierter Raumregel prüft die Datenwarnung zusätzlich Raum-Ist und Raum-Soll. Fehlende, veraltete oder mehrdeutige Raumwerte werden dadurch als eingeschränkte Überwachung gemeldet, nicht als Abkühlung oder Entwarnung. Ohne Raumregel oder mit `room.mode=disabled` bleiben diese beiden zusätzlichen Pflichtfelder ausgenommen.
- Zusätzlich dürfen die benötigten Exportsamples höchstens knapp drei Minuten alt sein. Für Geräteabfragen gelten weiterhin die konfigurierten Altersgrenzen, bei ISG normalerweise 15 Minuten. Deshalb beträgt die Erkennung eines vollständigen ISG-Leseausfalls ungefähr 15 + 5 Minuten; Exportausfälle und fehlende Pflichtfelder können früher auffallen.
- Optional ausgelassene Betriebsstatuszeilen sind **nicht AUS** und lösen allein keinen Datenalarm aus. Ein explizit aktiver Warmwasserstatus ist Voraussetzung für ein neues Warmwasser-Störungsmuster. Eine bekannte Null der Hauptregel wird nur geliefert, wenn andere gültige Werte das jeweilige Muster widerlegen.
- Temperaturtrends verlangen vollständige Minuten-Abfragepunkte mit gültigen Beobachtungen und gültige Endpunkte; keine extrapolierte Gauge-Differenz und kein Auffüllen fehlender Temperaturen mit Null. Minütliche Auswertung erzeugt keine zusätzliche Sensorauflösung: die Geräteabfrage bleibt unverändert.
- Alle Regeln verwenden `KeepLast` für fehlende Entscheidungsergebnisse, die Hauptregeln auch für Auswertungsfehler. Ein Datenverlust ist keine Entwarnung. Die separate Datenregel muss zusammen mit ihnen überwacht werden. **Ein technischer Fehler bei der Abfrage der Datenregel wird dagegen unmittelbar als Alarm gewertet**: Wenn Prometheus gar nicht antwortet, kann kein historisches Zeitfenster ausgewertet werden. Das spätere Benachrichtigungs-Gruppenwartefenster kann sehr kurze Ausfälle noch abfangen.
- Bestätigung und Erholung werden **in den Abfragen über vollständige Messfenster bewiesen**, nicht durch bloßen Zeitablauf in Grafana. Ausgabe 1 bedeutet bestätigtes Problem, 0 bedeutet bestätigte Erholung; Übergang/Unbekannt bleibt ohne Wert und hält den vorherigen Zustand. Die Rückmeldung darf nur „dieses überwachte Muster liegt nicht mehr vor“ bedeuten, nicht „die Anlage ist vollständig repariert“.
- **Grafanas native Felder `for` und `keep_firing_for` bleiben deshalb bei 0.** Effektive Zeiten stehen in `confirmation_window`/`recovery_window` und der privaten Konfiguration. Hintergrund: Grafana 12.4 kann `KeepLast` aus Pending trotz fehlender Daten nach Alerting überführen und aus Recovering trotz Datenverlust nach Normal zurückfallen. Der native Zustandstest hat den zweiten Fall tatsächlich reproduziert. Die Kombination aus vollständig geprüften Messfenstern und deaktivierten nativen Timern vermeidet beide Pfade. Das Minutenraster kann die Entscheidung um bis ungefähr eine weitere Minute verschieben.
- Keine separate Sofortnachricht für jeden kurz gemeldeten Fehler, Verdichterstart oder jede NHZ-Anforderung. Solche Zustände bleiben Diagnosekontext. Die Messung kann kurze Ereignisse zwischen Geräteabfragen übersehen.

## Einstellbare Werte

Die bestehenden Felder bleiben Pflichtfelder; unbekannte Felder und doppelte JSON-Schlüssel werden abgelehnt. `room` ist ein optionaler vollständiger Abschnitt: bisherige Konfigurationen der Version 1 ohne diesen Abschnitt behalten ihre drei Regeln. Das Beispiel enthält die Raumregel. Eine bereits eingerichtete Raumregel über `room.mode=disabled` pausieren, nicht den Abschnitt entfernen; der Schutz vor unerwartet entfernten Regeln würde dann abbrechen.

- `version`: derzeit `1`.
- `blocked.mode`, `progress.mode`, `data.mode`, optional `room.mode`: `notify` (für Telegram vorgesehen), `observe` (auswerten, aber kein Telegram-Routing), `disabled` (Grafana-Regel pausieren).
- `*.for_minutes`: Bestätigungszeit, ganze Minuten von 1 bis 360.
- `blocked.trend_minutes`, `progress.trend_minutes`: Beobachtungsfenster, 5 bis 360 Minuten; das Fortschrittsfenster darf nicht kürzer sein.
- `*.min_deficit_c`: Mindestabstand zum jeweils ausgelesenen Warmwasser- oder Raumsoll in °C Unterschied, 0,1 bis 30.
- `room.trend_minutes`: 30 bis 360 Minuten, im Startprofil 180. Für diesen gesamten Zeitraum muss der Raum mindestens um den Mindestabstand unter unverändertem Soll liegen.
- `room.min_fall_c`: mindestens erforderlicher Temperaturverlust über dieses Fenster, 0,1 bis 10 °C, im Startprofil 0,5. Zusätzlich ist der Erholungscheck der jüngsten 30 Minuten fest eingebaut.
- `*.max_rise_c`: höchstens tolerierter Temperaturanstieg im jeweiligen Fenster in K, 0 bis 10. Das sind Empfindlichkeitsparameter, keine Schutzgrenzen.
- `recovery_minutes`: 1 bis 120 Minuten durch gültige Messungen belegter Rückkehr vor Entwarnung. Keine reine Grafana-Wartefrist.
- `notification.group_minutes`: mindestens 1 Minute; Änderungen innerhalb derselben Alarmgruppe werden frühestens nach diesem Intervall erneut versandt.
- `notification.repeat_minutes`: Erinnerung für einen unveränderten Vorfall; standardmäßig 240 Minuten, ein Vielfaches des Gruppenintervalls. Das ist keine globale Nachrichtensperre für neue Probleme.

Anfangs keine Tageszusammenfassungen und keine automatische Nacht-Unterdrückung. Für einen Technikertermin ist eine zeitlich begrenzte Grafana-Stummschaltung vorzuziehen. Nicht gleichzeitig widersprüchliche dauerhafte Einstellungen in Dateien und UI pflegen: diese Regeln werden über die Provisioning-Schnittstelle verwaltet.

## Offline vorbereiten

Python 3.10+; zum expliziten Anwenden zusätzlich das bereits verwendete `requests`.

```sh
umask 077
mkdir -p private
cp heating-alerts.example.json private/heating-alerts.json
python -m scraper.heating_alerts validate
python -m scraper.heating_alerts render
```

Das Ergebnis liegt in `private/generated/alerting/heating.json` mit Modus 0600. Es enthält native **HTTP-Provisioning-Payloads**, keine direkt in ein Grafana-Dateiprovisioning-Verzeichnis zu kopierende YAML-Datei. Validierung und Rendering benötigen weder Netzwerk noch Telegram-Zugang. Ungültige Eingaben lassen vorhandene Ausgabe unverändert.

## Regeln ausdrücklich anwenden

Nur nach Freigabe auf der gewünschten Instanz; nicht aus Tests gegen Produktionssysteme arbeiten:

```sh
# GRAFANA_URL lokal auf die beabsichtigte interne Instanz setzen.
# Bei erforderlicher Authentifizierung: GRAFANA_TOKEN geschützt in der Umgebung.
python -m scraper.heating_alerts apply --grafana-url "$GRAFANA_URL"
```

Dies legt den Ordner **Heizungsüberwachung** (`smarthome-heating-alerts`) und dessen Gruppe `heating` an bzw. aktualisiert ausschließlich die eigenen drei beziehungsweise vier Regeln. Keine Containerneustarts, Heizungseingriffe, Änderungen an Dashboards oder anderen Alarmgruppen. Vorherige Gruppenstände werden privat unter `private/generated/alerting/backups/` gespeichert; unerwartete fremde Regeln in dieser Gruppe oder gleichnamige UIDs in anderen Gruppen führen zum Abbruch. Die Anwendung wird anschließend über Grafanas lesende Schnittstelle überprüft. Ein fehlgeschlagener Read-back ist kein Erfolg; bei API-Ausfällen den tatsächlichen Zustand anhand der Sicherung prüfen.

**Achtung:** `apply` ändert keine Benachrichtigungsroute und keinen Kontaktpunkt. Falls auf der Zielinstanz bereits eine passende Route oder ein aktiver Standardempfänger existiert, können neue Regeln darüber Nachrichten auslösen. Vor dem ersten Einspielen muss deshalb die tatsächliche Empfänger-/Routing-Konfiguration geprüft werden. `notify` allein richtet keinen Versand ein.

## Telegram separat verbinden

Nach eigener Bot-Erstellung und geschütztem lokalem Hinterlegen des Schlüssels:

1. Den beabsichtigten privaten Empfänger eindeutig zuordnen; niemals einfach den ersten Chat aus `getUpdates` übernehmen. Beispielsweise einen einmaligen lokal erzeugten Verbindungscode in den eigenen Bot-Chat schicken.
2. Einen Kontaktpunkt `heating-telegram` einrichten und eine ausdrücklich autorisierte Testnachricht bis zum Telefon prüfen. Schlüssel/Chat-ID privat halten; keine Tokens in Kommandozeilen, Browser-URLs, Logs oder Git.
3. Nach erfolgreicher Empfangsprüfung den separaten Befehl `route-telegram` ausführen. Er fügt die erzeugte `notification_route` **gezielt in die bestehende Policy ein**. Sie passt ausschließlich auf `project=smarthome`, `system=heating` und `notification=telegram`, bündelt nach `system` und enthält die einstellbaren Wiederholungen.
4. Beobachtungsregeln dürfen nicht über eine anderweitige Standardroute doch versandt werden. Bestehende Infrastrukturregeln nicht ungefragt auf Telegram umleiten.
5. Den deutschen Meldungstext, Entwarnung, Telefon-Benachrichtigungsrechte und interne Dashboard-Links tatsächlich prüfen. Interne Links benötigen unterwegs passenden Heimnetz-/VPN-Zugriff.

```sh
# Aktiviert automatischen Versand; erst nach bestätigtem Testempfang ausführen.
python -m scraper.heating_alerts route-telegram --grafana-url "$GRAFANA_URL"
```

Dieser Befehl verlangt genau eine bereits eingerichtete Telegram-Integration namens `heating-telegram` mit zugelassenen Rückmeldungen. Er liest weder Bot-Schlüssel noch Empfänger aus lokalen Dateien, erstellt keinen Kontaktpunkt und sendet keine Testnachricht. Er kann die manuelle Empfänger-/Empfangsprüfung nicht selbst ersetzen. Eine bereits aktive Störung kann nach dem Freischalten regulär benachrichtigt werden.

Die Grafana-Schnittstelle setzt technisch den ganzen Policy-Baum. Deshalb wird der bestehende Baum eingelesen, nur der eigene Zweig ergänzt/aktualisiert, vorher privat gesichert und direkt vor dem Schreiben nochmals auf zwischenzeitliche Änderungen geprüft. Andere Empfänger, Standardroute und Unterzweige bleiben erhalten. Mehrdeutige/nested eigene Routen oder extern dateiprovisionierte Policies werden abgelehnt. Eine vorher in der UI bearbeitbare Policy wird nicht durch API-Provenienz gesperrt. Es gibt keine atomare bedingte Aktualisierung: währenddessen nicht parallel die Policy bearbeiten. Die gespeicherte Policy wird zurückgelesen; die **laufende Alertmanager-Konfiguration kann anschließend bis etwa 60 Sekunden hinterherhinken**. Sie lässt sich lesend über `/api/alertmanager/grafana/api/v2/status` prüfen; Antworten nicht mit eventuell enthaltenen privaten Kontaktinformationen veröffentlichen.

Nach Änderungen an `notification.*` erneut `route-telegram` ausführen; `apply` aktualisiert absichtlich nur die Regelgruppe. Nach Änderungen an Regelbedingungen oder `mode` genügt `apply`. Gleiche Konfiguration erzeugt keine doppelten Routen. Es sind keine Neustarts nötig. Für eine vorübergehende Pause bevorzugt eine zeitlich begrenzte Grafana-Stummschaltung verwenden.

Die erste Nachricht wartet nach bestätigtem Alarm eine weitere Minute. Änderungen und Entwarnungen werden mit dem Gruppenintervall gebündelt (standardmäßig 15 Minuten); unveränderte Probleme werden standardmäßig alle vier Stunden erinnert. Die Entwarnung setzt zuerst das vollständige Erholungsfenster der Regel voraus und kann zusätzlich bis zum nächsten Gruppenversand warten. Das ist keine globale Vier-Stunden-Sperre für neue Probleme.

Ein ganzer Pi-/Grafana-Ausfall braucht eine getrennte externe Überwachung und ist nicht Teil dieser Funktion.

## Tests und Rücknahme

```sh
python -m unittest discover -s tests -p 'test_heating_alerts*.py' -v
# Optional echte PromQL-Auswertung und eine wegwerfbare Grafana-Instanz:
PROMTOOL_TEST_BINARY=/path/to/promtool \
GRAFANA_TEST_HOME=/path/to/grafana \
python -m unittest discover -s tests -p 'test_heating_alerts*.py' -v
```

Ohne die Tools werden die entsprechenden Integrationstests ausdrücklich übersprungen. Mit Tools prüfen sie echte PromQL-Abfragen, Pausen/Erwärmung/Sollwechsel/Datenlücken, Bestätigungs-/Erholungszeiten, native Grafana-Provisionierung, Schutz fremder Regeln und Grafanas Verhalten bei fehlenden Daten während eines Alarms und während der Erholung. Zusätzlich werden wiederholtes gezieltes Zusammenführen der Policy, Empfänger-Konflikte und die native Empfängerauswahl für echte fiktive Grafana-Regelauswertungen geprüft: nur die drei `notify`-Heizungsfälle gelangen zum vorgesehenen Empfänger, nicht Beobachtung, Infrastruktur oder andere Systeme. Die Raumregel wird mit unterschiedlichen ausgelesenen Sollwerten, Sollwertwechseln, langsamer/erneuter Erwärmung sowie fehlenden, veralteten und mehrdeutigen Raumdaten geprüft. Vor diesen Testalarmen wird der fiktive Telegram-Kontakt durch einen reinen Loopback-WebHook ersetzt; Tests senden nichts an Telegram. Der HTTP-Datenlieferant im Grafana-Zustandstest ist fiktiv; der Grafana-Zustandsautomat selbst läuft unverändert. Historische private Vergleiche sind zusätzliche lokale Nachweise, keine öffentlichen Testfixtures.

Zur Rücknahme einer bestehenden Version den gesicherten `group`-Inhalt über denselben gezielten Gruppen-Endpunkt zurückspielen. Bei erstmaliger Einrichtung gibt es noch keinen Vorgänger: dann ausschließlich die tatsächlich eingerichteten eigenen UIDs entfernen bzw. vorläufig pausieren. Niemals gesamte Alerting-Konfiguration, Datenbank oder fremde Gruppen löschen. Kontaktpunkt/Route sind eine separate Bereitstellung. `route-telegram` sichert den vorherigen Policy-Baum unter `private/generated/alerting/backups/policy-before-*.json`. Zur Rücknahme nur den eindeutig zugehörigen Zweig entfernen bzw. auf seinen vorherigen Stand setzen; einen gesamten alten Baum nur zurückspielen, wenn zwischenzeitliche fremde Änderungen ausgeschlossen sind. Keine Sammellöschung aller Policies oder Kontaktpunkte.

Primärquellen: [Grafana 12.4 Auswertung](https://grafana.com/docs/grafana/v12.4/alerting/fundamentals/alert-rule-evaluation/), [Abfragen/Bedingungen](https://grafana.com/docs/grafana/v12.4/alerting/fundamentals/alert-rules/queries-conditions/), [native HTTP-Provisioning-Definition](https://github.com/grafana/grafana/blob/v12.4.0/pkg/services/ngalert/api/tooling/definitions/provisioning_alert_rules.go). Insbesondere heißt die native Erholungsdauer in der HTTP-Schnittstelle `keep_firing_for`, im Dateiexport dagegen `keepFiringFor`. Hier bleiben beide nativen Timer bewusst aus; die Wirkdauer wird durch die Abfragen abgesichert. Das Verhalten von `KeepLast` ist im [Grafana-12.4-Zustandsautomaten](https://github.com/grafana/grafana/blob/v12.4.0/pkg/services/ngalert/state/state.go) nachvollziehbar.
