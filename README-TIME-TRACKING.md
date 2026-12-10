# Automazione consuntivo ore — 13oolean

## Stato e ambiente

Questa è una prima implementazione per la repository di test `Mene203/automazione-ore`.

Il Project di test configurato è **AIRA - Automazione ore (test), Project #6**:

`https://github.com/users/Mene203/projects/6`

Il pacchetto contiene parser `/ore`, validazione globale, sincronizzazione GraphQL del Project V2, workflow GitHub Actions, template Issue, report CSV e test automatici.

Il codice è pronto per il collaudo locale e per la revisione. Non è stato eseguito un test end-to-end con GitHub GraphQL né una mutazione reale del Project #6: queste operazioni richiedono credenziali Project e verifica dei campi reali.

## File inclusi

- `.github/scripts/time-tracking/time_tracking.py`: parser, registro, validazione, sincronizzazione Project V2 e report.
- `.github/scripts/time-tracking/test_time_tracking.py`: test automatici di parsing, controlli, mutazioni simulate e report.
- `.github/workflows/time-tracking.yml`: eventi Issue, commenti e PR; esecuzioni serializzate per evitare ricalcoli concorrenti.
- `.github/ISSUE_TEMPLATE/attivita.yml`: selezione del ruolo pianificato e stima.
- `pianificazione.toml`: membri, ruoli, tariffe, budget, Project e nomi dei campi.
- `README-TIME-TRACKING.md`: istruzioni e limiti.

## Modalità senza token Project

Il workflow funziona anche senza creare un PAT:

- usa il `GITHUB_TOKEN` automatico con permessi di sola lettura per leggere Issue, PR e commenti;
- analizza i comandi `/ore`;
- esegue le validazioni e genera gli artifact CSV;
- **non** aggiunge Issue al Project e **non** modifica campi o stati del Project;
- nei report la colonna Sprint resta vuota perché senza accesso al Project non è possibile leggere le iterazioni.

Questa modalità consente di integrare i file, verificare parser e rendiconti e collaudare il flusso senza concedere autorizzazioni aggiuntive.

## Sincronizzazione del Project

Per abilitare l'aggiornamento automatico del Project personale #6, creare il repository secret `PROJECTS_TOKEN`.

Poiché `Mene203/automazione-ore` è pubblico, per un **Personal Access Token classic** bastano gli scope:

- `public_repo` — lettura/scrittura sui repository pubblici accessibili all'account; è più ampio della sola repository di test;
- `project` — lettura e scrittura dei Projects V2.

Non selezionare lo scope `repo` completo per questo repository pubblico. Il valore del token va salvato esclusivamente in **Settings → Secrets and variables → Actions** con nome `PROJECTS_TOKEN`; non va mai scritto nei file o condiviso in chat.

Per un Project di organizzazione, la modalità prevista è una GitHub App installata nell'organizzazione con permessi `Issues: read`, `Pull requests: read` e `Organization projects: write`. La App originale 13oolean-bot non va modificata per i test della repository personale.

## Campi richiesti nel Project #6

Il Project deve contenere i seguenti campi nativi con i tipi indicati:

| Campo | Tipo | Uso |
|---|---|---|
| `Ruolo` | Single select | Ruolo pianificato dell'Issue |
| `Estimate` | Number | Ore preventivate sull'Issue |
| `Sprint` | Iteration | Sprint della pianificazione |
| `Status` | Single select | Stato di lavorazione |

Nel campo `Ruolo` devono esistere le sei opzioni configurate. In `Status` devono esistere `In review` e `Done`. I campi `Ore effettive`, `Costo effettivo` e `Ore residue` sono invece Issue fields definiti nelle impostazioni dell'account proprietario, con visibilità `Public`. Devono essere aggiunti alla vista del Project #6. Lo script li riconosce tramite `isIssueField` e aggiorna i valori sulla Issue con la mutazione GraphQL `setIssueFieldValue`; non sono campi numerici nativi Project V2.

Lo script verifica nomi, tipi e opzioni prima di modificare il Project. Se un campo manca o ha un tipo errato, il workflow si interrompe con un errore esplicito.

## Sintassi dei commenti

```text
/ore 09:00-12:00 Analista
/ore 2026-12-05 14:00-16:30 Programmatore
```

Il ruolo è obbligatorio ed è quello effettivamente svolto nella sessione. Il campo Project `Ruolo` resta il ruolo pianificato dell'Issue.

È ammesso un solo comando `/ore` per commento. Per correggere una registrazione si modifica o si elimina il commento originale; il registro viene ricalcolato dai commenti correnti. Senza data esplicita, il giorno di lavoro è il giorno di creazione del commento.

## Regole di validazione

- autore del commento presente in `[team.members]`;
- ruolo presente in `[roles]`;
- data non futura, intervallo temporale valido e interamente compreso nel periodo di rendicontazione configurato (`2026-11-04`–`2027-03-19`);
- durata massima per singola registrazione configurabile (default 12 ore);
- fine dell'intervallo non oltre 30 minuti dalla creazione o ultima modifica del commento;
- sovrapposizioni dello stesso autore, anche tra Issue diverse;
- soglia giornaliera dello stesso autore (default 8 ore);
- registrazioni anomale formalmente valide marcate `Da verificare` ed escluse dai totali fino alla correzione;
- commenti su PR conteggiati soltanto quando `closingIssuesReferences` identifica esattamente una Issue nello stesso repository; nessuna duplicazione su più Issue.

Le registrazioni formalmente non valide vengono riportate in `anomalie.csv` e non entrano nei totali.

## Comportamento degli eventi

- Issue aperta: aggiunta al Project, `Status` impostato su `Backlog`, sincronizzazione di ruolo pianificato e stima; assegnazione dello Sprint corrente.
- Issue modificata: aggiornamento o cancellazione dei valori pianificati e ricalcolo delle ore residue.
- Issue chiusa: `Status` impostato su `Done`.
- Issue riaperta: `Status` riportato su `Ready`.
- Commento `/ore` creato, modificato o eliminato: ricalcolo completo del registro, aggiornamento dei totali e dei report.
- PR aperta o pronta per revisione: Issue collegate nello stesso repository impostate su `In review`.
- PR unita: Issue collegate nello stesso repository impostate su `Done`.
- PR chiusa senza merge: le Issue aperte tornano su `In progress`, salvo che un'altra PR non bozza le mantenga in revisione.

Il workflow usa una singola concurrency group globale con coda, perché ogni esecuzione rilegge l'intero registro e aggiorna aggregati condivisi. Questo evita scritture concorrenti che potrebbero sovrascrivere valori calcolati da snapshot diversi. GitHub ammette fino a 100 esecuzioni in attesa nella stessa coda; oltre tale limite gli eventi aggiuntivi non vengono accodati.

## Configurazione e test locali

Richiede Python 3.11 o successivo.

```bash
python3 .github/scripts/time-tracking/time_tracking.py --validate-config
python3 -m unittest discover -s .github/scripts/time-tracking -p 'test_*.py' -v
python3 -m py_compile .github/scripts/time-tracking/time_tracking.py
```

## Report

Il workflow carica un artifact `consuntivo-ore-N` con:

- `consuntivo-dettaglio.csv`
- `consuntivo-persona-ruolo-sprint.csv`
- `consuntivo-per-issue.csv`
- `anomalie.csv`
- `budget-per-ruolo.csv`
- `budget-per-persona.csv`
- `budget-per-persona-ruolo.csv`

Gli aggregati persona/ruolo/Sprint sono prodotti dai commenti e non dal campo `Ruolo` del Project. In modalità senza token Project, Sprint è vuoto e viene indicato come `Fuori iterazione` negli aggregati.

È presente anche `budget-per-persona-ruolo.csv`. La sezione opzionale `[budget.hours_by_member_role]` in `pianificazione.toml` è volutamente vuota: i dati disponibili specificano 95 ore per ciascun componente e un budget aggregato per ruolo, ma non contengono la matrice approvata componente × ruolo. Non viene quindi inventata né ripartita uniformemente. Quando la matrice sarà disponibile, dovrà contenere tutti i ruoli per ciascun membro e riconciliare sia il totale individuale sia il totale per ruolo.

## Limiti del collaudo

I test locali verificano regole e chiamate simulate. Prima di considerare la soluzione pronta per produzione restano da eseguire:

1. verifica in sola lettura dello schema effettivo del Project #6;
2. prova di aggiunta di una Issue di test al Project;
3. prova di aggiornamento e cancellazione dei campi numerici;
4. prova del ciclo `/ore` creato, modificato ed eliminato tramite Actions;
5. verifica dell'artifact CSV prodotto da un'esecuzione reale.

Restano inoltre fuori da questa prima implementazione:
- fotografia iniziale delle stime per Sprint e storico burndown non alterabile;
- archivio storico permanente dei report (gli artifact Actions hanno retention di 30 giorni);
- generazione di un report LaTeX dedicato: questa versione produce CSV e lascia separata la compilazione LaTeX esistente.

Questi elementi vanno progettati prima di dichiarare completato il sistema di rendicontazione definitivo.

Tutte le prove di integrazione devono rimanere nella repository personale `Mene203/automazione-ore`, senza toccare la repository o il Project originali di Team-13oolean.
