# Dawa Diary — PS-01: Continuity of Care Across Hospitals

A patient record that travels with the patient, so every doctor starts with the full history.

## Problem
Patients in Kolkata carry loose paper prescriptions between SSKM, NRS, Medical College and private hospitals. Papers get lost, tests get repeated, allergies get missed in 3-minute OPD visits.

## Solution
One memory per patient. Every visit (text / voice / photo of prescription) is saved. Next doctor gets a 30-second summary with:
- Allergy clash alerts
- Recently repeated test alerts
- Bengali + English, patient can delete history

## Demo (Save → Return → Retrieve → Continue)
1. Save: Visit 1 at SSKM — Allergy = Penicillin, Test = CBC
2. Return: Weeks later, different hospital — NRS
3. Retrieve: New visit for Fever, doctor wants Penicillin + CBC
4. Continue: Summary shows both + RED flags for allergy + repeated test

## How to Run
Backend:
pip install -r requirements.txt
uvicorn main:app --reload --port 8000
Frontend:
npm install
npm run preview

## Where Geniffy is used
- `memory.py` is the ONLY file that talks to Geniffy (server-side only)
- `recall()` calls `briefing()` BEFORE a summary is shown
- `remember()` saves after a visit
- `correct()` when a medicine is stopped / dose changes
- `forget()` for Delete History

Test data only. GENIFFY_API_KEY is in `.env` (never committed).
