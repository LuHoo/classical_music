# Ad-hoc TIDAL-playlists (consumptie-luik)

Gebruikershandleiding voor `scripts/create_adhoc_playlist.py` (#476).

## Wat het is

Een lokaal handgereedschap dat vanuit een **vrije lijst TIDAL-URL's** één UNLISTED-playlist aanmaakt. Het is een **consumptie-object** in de zin van #379: geen manifest, geen journaal, geen besluitrecord, geen wijziging aan canonieke data of docs-ankers. De curator-kwaliteitsgate ("no arbitrary tracks" voor vergelijkingsplaylists) blijft onaangeroerd; dit luik is er bewust naast gezet voor luisterlijsten buiten het curatorproces (bijv. programmamuziek bij een ritueel).

## Gebruik

```bash
source ~/.tidal/env   # TIDAL_CLIENT_ID + TIDAL_USER_REFRESH_TOKEN (grant: playlists.read playlists.write)

# Preview: lijst oplossen en printen, niets schrijven (default)
python3 scripts/create_adhoc_playlist.py \
  --name "Meesterverheffing — Muziek [2]" \
  --from-file muziek2.txt

# Aanmaken
python3 scripts/create_adhoc_playlist.py \
  --name "Meesterverheffing — Muziek [2]" \
  --description "Kandidaten Muziek [2], reis van de Gezel" \
  --from-file muziek2.txt --apply
```

Het invoerbestand bevat één URL per regel; regels beginnend met `#` en lege regels worden genegeerd. Accepteert:

- `https://tidal.com/track/<id>` (ook `listen.tidal.com`, `desktop.tidal.com`, `/browse/`-paden) → de track;
- `https://tidal.com/album/<id>` → **alle albumtracks** in itemIndex-volgorde (zelfde expansie als de earmarked-route); niet-trackitems (bv. video's) worden expliciet gerapporteerd, niet stilzwijgend opgenomen.

Alle andere URL's (playlist-, artist-, mix-URL's, http, andere hosts) leiden tot fail-closed weigering.

## Fail-closed-gedrag

- **Geen journaal**: één shot. Bij een mislukte batch-append stopt het script met de playlist-ID in de foutmelding en de instructie de incomplete playlist handmatig in TIDAL te verwijderen en opnieuw te draaien; er wordt nooit over een halve playlist heen verder geschreven.
- Na elke batch wordt de live volgorde via `snapshot()` vergeleken met het plan (met de `numberOfItems`-tolerantie uit #334 en de niet-track-weigering uit de vergelijkingsroute).
- Idempotency-keys zijn deterministisch (`uuid5` over naam + beschrijving + sha256 van de tracklijst + operatie), zodat een retry na netwerkstoring dezelfde mutatie herhaalt in plaats van te verdubbelen.
- Duplicaten in de invoer worden verwijderd (en gerapporteerd in de preview).

## Wat het niet is

- Geen GitHub-workflow: geen Actions-integratie, geen rotatie of opruiming, geen duurmetadata. Eventuele automatisering volgt het ADR-pad van #379.
- Geen curatorbesluit-route: uitvoeringen die hierin belanden, worden níet geregistreerd als performance of aanbeveling. Wil je een opname in de collectie opnemen, dan volgt daarvoor gewoonlijk de bestaande intake/earmarked-route.
