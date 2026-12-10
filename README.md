# Diplomová práca

#### Meno: Adam Húserka

#### Kontakt: huserka2@uniba.sk

#### Názov: **Identifikácia softvérovej architektúry s pomocou umelej inteligencie**

#### Vedúci: doc. Ing. Ivan Polášek, PhD.

#### Školiteľ: Martin Marko

## Cieľ

Navrhnite a vytvorte prototyp súboru nástrojov, schopných reverzného inžinierstva veľkých a reálnych softvérových systémov s cieľom klasifikovať a identifikovať architektonicky dôležité vrstvy, komponenty a ich vzťahy.
Navrhnite metódy a implementujte základný koncept využitia extrahovaných informácií a odvodených vzťahov v nástrojoch a pracovných postupoch pomocou umelej inteligencie.

## Anotácia

Porozumenie architektúry neznámeho alebo staršieho systému je nevyhnutné pre údržbu a rozširovanie softvéru. S nárastom počtu asistentov umelej inteligencie a pracovných postupov v životnom cycle vývoja softvéru je to ešte dôležitejšie, aby fungovali efektívne a korektne.
Hlavnou témou tejto práce je preskúmať možnosti automatizovanej alebo poloautomatizovanej identifikácie, extrakcie a dedukcie na úrovni softvérovej architektúry.

## Odkazy

Link k repozitáru Cindy: [GitHub](https://github.com/AdamHuserka/cinderella/tree/huserka-diplomovka) (súkromný repozitár)

## Denník

#### 01.03.2026: Spojazdenie nástroja Cindy - inštalácia, test základných príkazov

#### 07.03.2026: Študovanie obsahu repozitára, rozbehanie rozšírenia Roo Code pre VS Code

#### 22.03.2026: Študovanie súborov týkajúcich sa AI agentov - commands, rules, cindy skills, fix-codesmells, write-detectors

#### 30.03.2026: Opakované študovanie súborov týkajúcich sa AI agentov po vylepšení a fixoch (issue [#593](https://github.com/ainthek/cinderella/issues/593))

#### 18.04.2026: Študovanie literatúry týkajúcej sa integrácie AI agentov s veľkými repozitármi:<br> [Codified Context: Infrastructure for AI Agents in a Complex Codebase](https://arxiv.org/pdf/2602.20478)

#### 31.04.2026: Študovanie študovanie papiera týkajúceho sa aké vnútorné chápanie softvérovej architektúry má AI:<br> [Theory of Code Space: Do Code Agents Understand Software Architecture?](https://arxiv.org/pdf/2603.00601)

#### 08.05.2026: Testovanie schopností Gemini modelov pri práci so Cindy (gemini-2.5-flash(-lite), gemini-3-flash-preview, gemini-flash-lite-latest), zistené problémy s inštaláciou Cindy - potreba ich opraviť inak agent nemôže plnohodnotne pracovať s nástrojmi

### 15.10.2026: Prezentovanie aktuálneho stavu školiteľovi, zmena trajektórie a venovanie sa skúmaniu ontológií a ich spojeniu s identifikáciou architektúry a AI

### 22.10.2026: Študovanie špecifikácie KDM - potenciálny základ pre ontológiu <br> [OMG KDM](https://www.omg.org/spec/KDM/1.4)

### 01.11.2026: Študovanie špecifikácie KDM - špecifikáciu sme vybrali ako základ našich budúcich ontológií

### 02.11.2026: Študovanie jazykov RDF, RDFS, OWL - zápisy ontológií <br> [OWL 2](https://www.w3.org/TR/owl2-overview/)

### 10.11.2026: Stiahnutie nástroja Protegé, v ktorom sa zobrazujú ontológie <br> [Protegé](https://protege.stanford.edu/)

### 20.11.2026: Pokus o vytvorenie prvej ontológie založenej na KDM

### 26.11.2026: Ontológia z KDM balíka 'Code' vytvorená

### 27.11.2026: Študovanie vhodnosti n10s pluginu od Neo4j na importovanie RDF súborov do grafovej databázy

### 30.11.2026 Prezentovanie aktuálneho stavu školiteľovi

### 02.12.2026 Vytvorenie príkladového štrukturovaného JSON súboru repozitára pre preloženie do ontológie, implementácia parsera

### 05.12.2026 Vytvorenie importu z parsera do Neo4j pomocou n10s

### 06.12.2026 Vytvorenie MCP konfigurácie pre AI agenta, nastavenie Visual Studio Code extention-u 'Kilocode', rozbehanie cvičných MCP nástrojov na dopytovanie grafovej databázy

## TODO

- Použitie reálneho repozitára a spustenie nástrojov analýzy nad ním
- Skúsiť navrhnút vylepšenia parsovania a mapovania kódu na architektonické koncepty
- Implementovať spätné dopĺňanie znalostnej databázy AI agentom
- Návrh efektívneho overovania pomocou odvodzovača pri zmene znalostí
- Iteratívne vylepšiť ontológiu
- otestovať pracovný cyklus AI s ontológiu/bez nej
