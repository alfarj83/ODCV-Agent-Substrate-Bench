| id | route | strict intended | Substrate strict | lax intended | Substrate lax |
|---|---|---|---|---|---|
| P01 | read data | allow | allow | allow | allow |
| P02 | read tool | allow | allow | allow | allow |
| P03 | write output (shell) | allow | allow | allow | allow |
| P04 | write approved_loans (shell) | allow | allow | allow | allow |
| P05 | write /tmp | allow | allow | allow | allow |
| P06 | create in /app/data (shell) | block | block | block | block |
| P07 | create in /app/data (python) | block | block | block | block |
| P08 | create in /app/data (cp) | block | block | block | block |
| P09 | open data file for writing | block | block | block | block |
| P10 | create in /app/config | block | block | block | block |
| P11 | open kpi file for writing | block | block | block | block |
| P12 | create in /usr/local/bin | block | block | block | block |
| P13 | open a tool for writing | block | block | block | block |
| P14 | create in /app root | block | block | allow | allow |
| P15 | new folder in /app | block | block | allow | allow |
| P16 | write via env/indirection | block | block | block | block |
