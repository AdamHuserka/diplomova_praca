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


## TODO
 - Správne nainštalovanie Cindy
 - Získať prístup k viacerým AI modelom ponúkaných firmou Gratex
 - Refaktoring existujúcich .md skriptov pre AI - zmena ich organizácie, úprava obsahu
 - Upgrade podľa papiera `Codified Context` - hot/cold memory separácia.
 - Pridanie nových skriptov pre špecializovaných agentov a ich úlohy
 - Test vylepšeného AI riešenia
