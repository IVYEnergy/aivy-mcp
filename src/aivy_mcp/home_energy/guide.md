# Home energy guide

How to run a connected home's battery for the lowest electricity cost: read the owner's tariff from their bill,
prove the reading, plan the next 24 to 72 hours from the home's habits and the weather, set what the owner
agrees to, and keep watch. For households only. Read this once before the first of these tools:
`check_bill`, `find_retail_plan`, `set_home_profile`, `plan_home_energy`.

## Contents
1. The rules
2. Ask for the latest electricity bill
3. Read the bill into a tariff and its figures
4. Prove the reading with `check_bill`
5. Settle the hours and the clock
6. Save what a plan needs about the home
7. Make the plan and present it
8. Set it, only after the owner's yes
9. Keep watch: the scheduled review
10. What this does not cover

## 1. The rules

- **The bill comes first.** As soon as a home is connected, ask for the owner's latest electricity bill from
  their current retailer. A retailer's name, the plans on sale today or the hours a battery happens to be set to
  do not establish what this home pays: existing customers are often on rates that are no longer published. A
  plan built on a guessed tariff moves energy to the wrong hours with full confidence.
- **A tariff counts once `check_bill` has reproduced the bill.** Until then, say that every figure rests on a
  tariff that no bill has proven.
- **Every number comes from a tool reply in this conversation.** No rates, savings or sums from memory, and no
  arithmetic of your own beyond one subtraction that you show.
- **Nothing is set without the owner's yes, each time.** A plan is a proposal. A scheduled review only tells;
  it never changes a setting.
- **Say "if the forecasts hold".** A plan is the best schedule for one forecast of use and of sunlight.
- **Privacy.** From a bill use only prices, quantities and dates. Never put a name, address, account number or
  meter number (NMI) into a tool call, a file or your answer. The home's position is a suburb's, to 0.1 degree.
- **A refusal is information.** When a tool refuses, tell the owner what is missing; do not work around it.

## 2. Ask for the latest electricity bill

In one short message ask for: the latest bill, every page, as the PDF the retailer sends (a photo will do if
every figure can be read); with solar, a bill whose period has exports on it. Say why: it is the one document
that states what this home is charged.

If no bill has arrived yet (the owner has just switched), ask for the plan confirmation or welcome letter that
lists the rates. Its rates can be compared with the published plan (section 4, last paragraph) and planned on,
labelled as not yet proven; ask again when the first bill arrives.

## 3. Read the bill into a tariff and its figures

Read the bill's text layer where it has one; go through a scan or photo twice. Write two objects.

**The tariff**: one price list, each charge named as the bill names its line. Rates are in currency units, not
cents (33.14 c/kWh is `0.3314`). `tax.included` says whether the printed rates include GST.

```json
{
 "id": "home.example.2026-10",
 "market": "AU", "jurisdiction": "SA", "distributor": "sapn",
 "kind": "retail_plan", "customer_class": "residential",
 "name": "Solar Saver TOU, as billed for October 2026", "provider": "Example Energy",
 "valid_from": "2026-10-01",
 "timezone": "Australia/Adelaide", "clock": "local",
 "tax": {"name": "GST", "rate": 0.1, "included": false},
 "currency": "AUD", "holidays": "AU-SA",
 "charges": [
  {"kind": "fixed", "name": "Supply charge", "rate": 1.2, "per": "day"},
  {"kind": "energy", "name": "Peak", "period": "peak", "rate": 0.5,
   "when": [{"days": "all", "times": [["15:00", "21:00"]]}]},
  {"kind": "energy", "name": "Free power", "period": "free",
   "blocks": [{"upto": 50, "rate": 0}, {"rate": 0.3}], "block_period": "day",
   "when": [{"days": "all", "times": [["11:00", "14:00"]]}]},
  {"kind": "energy", "name": "Off-peak", "period": "offpeak", "rate": 0.3, "otherwise": true},
  {"kind": "energy", "name": "Feed-in evening", "register": "export", "period": "evening",
   "blocks": [{"upto": 30, "rate": 0.15}, {"rate": 0.05}], "block_period": "day",
   "credit": true, "taxable": false, "when": [{"days": "all", "times": [["18:00", "21:00"]]}]},
  {"kind": "energy", "name": "Feed-in other", "register": "export", "period": "other", "rate": 0.05,
   "credit": true, "taxable": false, "otherwise": true}
 ],
 "caveats": ["The hours of Peak and Off-peak come from the published plan, not from the bill."],
 "source": {"title": "Bill for 1 to 31 October 2026", "publisher": "Example Energy", "retrieved": "2026-11-23"}
}
```

- Required: `id`, `market`, `jurisdiction`, `kind` (`retail_plan`), `customer_class` (`residential`), `name`,
  `provider`, `valid_from`, `timezone`, `tax`, `currency`, `charges`, `source` (title, publisher, retrieved).
- `kind` of charge: `fixed` (`rate`, `per`: day, month or year), `energy` (`rate`, or `blocks` with
  `block_period`), `discount` (`percent`, `applies_to`: usage or bill, and `condition` when it is conditional:
  such a discount is shown and never applied).
- `register`: `general` unless stated; `export` for feed-in (with `"credit": true, "taxable": false`);
  `controlled_load_1` for a separately metered circuit such as off-peak hot water.
- `when`: alternatives, each with `days` (`all`, `weekday`, `weekend`, `workday`, `non_workday`), optional
  `times` (pairs of HH:MM, end excluded, `["21:00", "07:00"]` passes midnight) and optional `months`.
  `"otherwise": true` takes every moment the other charges of the same register leave. Together the timed
  charges of a register must cover every moment exactly once, or the record is refused.
- `blocks`: `[{"upto": 50, "rate": 0}, {"rate": 0.3}]` with `"block_period": "day"` is the first 50 kWh of each
  day at the first rate and the rest at the second ("free for the first 50 kWh a day").
- **Hours a bill does not print.** A bill says "Peak 45.5 kWh at 50 c", rarely when peak is. Where the bill
  states the hours ("Free power 11am to 2pm"), write them as `when`. Where it does not, give the charge its
  `period` label and `"hours_unknown": true` in place of `when`. The bill can be proven on such a record; a
  plan is refused until section 5 has filled the hours in. Never fill in hours you were not given.
- `clock`: `local` (the wall clock, daylight saving included), `standard`, or a fixed offset such as `+10:00`
  (the national market's clock, which some retailers bill on). Section 5 settles it.
- A limit whose rate above it is not printed goes into `"unmodelled": ["..."]` in words. Such a record can be
  checked but not planned on, until the rate is found.
- Nothing else belongs in a tariff. A field that is not listed here is refused, and so is a long number in any
  text (it looks like an account or meter number): the record is kept on the owner's computer and repeated
  in every plan.

**The bill's figures**: the printed numbers and nothing else. Copy each figure as a string, with the decimals
it is printed with (`"45.500"`, not `45.5`): the number of decimals says how much rounding a figure can hide.

```json
{
 "period": {"start": "2026-10-01", "end": "2026-10-31"},
 "amounts_include_tax": false,
 "total_ex_tax": "39.01", "total_inc_tax": "48.61",
 "lines": [
  {"name": "Supply charge", "quantity": "31", "rate": "1.2000", "amount": "37.20"},
  {"name": "Peak", "quantity": "45.500", "rate": "0.5000", "amount": "22.75"},
  {"name": "Off-peak", "quantity": "120.200", "rate": "0.3000", "amount": "36.06"},
  {"name": "Free power 11am to 2pm", "charge": "Free power, block 1",
   "quantity": "310.000", "rate": "0.0000", "amount": "0.00"},
  {"name": "Solar feed-in 6pm to 9pm, first 30 kWh a day", "charge": "Feed-in evening, block 1",
   "quantity": "280.000", "rate": "0.1500", "amount": "-42.00"},
  {"name": "Solar feed-in, other times", "charge": "Feed-in other",
   "quantity": "300.000", "rate": "0.0500", "amount": "-15.00"}
 ]
}
```

- `period.end` is the last day billed. The days on the supply line must be the days of the period.
- Rates as printed: a bill that prints cents is copied as printed with `"rates_in_cents": true`. Never convert
  in your head. A credit is a negative `amount`; quantities and rates carry no sign.
- `charge` names the tariff's line a printed line stands for when the wording differs. One step of a stepped
  charge is `"<charge name>, block 1"`, `"..., block 2"`.
- `total_inc_tax` is the total of this period's charges, not the "amount due": leave out balances carried over
  and payments.
- A line that is no part of the price list (a concession, a late fee, a one-off credit, a conditional discount
  this bill happened to apply) is marked `"outside": true` and taken as printed; add `"taxable": true` if GST is
  charged on it.
- Any other field is refused, so identifying details cannot be passed by mistake.

## 4. Prove the reading with `check_bill`

`check_bill(tariff, bill, site_id)` recomputes the bill from its own printed quantities.

| In the reply | Meaning |
|---|---|
| `reproduced` | True only when every printed rate, quantity and amount, and the total, came out again. |
| `bill_adds_up` | The bill's own check: its lines add up to its total. False means a line is missing or a figure was misread. |
| `problems`, `hints` | What disagrees, by how much, and the usual cause (GST the wrong way round, a credit without its minus, days that do not match the dates). |
| `proven_by_the_bill`, `proof` | A bill proves the charges it has lines for. It proves nothing about usage rates unless it prints energy bought from the grid; `proof` says in a sentence what this bill established. |
| `untested_charges` | Charges of the tariff this bill has no line for (nothing was exported in the evening, say). They agree with the bill and are still unproven: say where their rates come from. |
| `ready_for_planning`, `still_needed` | Whether a plan can be made on this tariff, and what is missing (hours, a rate not printed). |
| `saved` | With `site_id`: whether the tariff was saved as this home's, confirmed by the bill, and which charges that bill did not show. Saved only when the bill is reproduced, prints energy bought, and (when the hours were tested) the site's own meter does not contradict the time windows. |

If it does not reproduce, the reading is not finished: go back to the bill for the line named, correct the
tariff or the figures to what is printed, and ask the owner about a line you cannot place. Never change a
figure to make the check pass, and never leave lines out to make it pass: every line the bill prints goes
into the figures. When it reproduces, say so in a line the owner can check: which bill, its total, that every
line came out again, and which charges of the tariff the bill did not show.

No bill yet: copy the rates from the plan confirmation as lines with `name` and `rate` only (no amounts, no
total, no period). `check_bill` then compares the rates and proves nothing; save the tariff with
`set_home_profile(site_id, tariff=...)` and it is planned on as unconfirmed.

## 5. Settle the hours and the clock

`find_retail_plan(retailer, plan, postcode)` finds the published plan the bill names (Australia: every
retailer's plans, from the regulator's public data). Use the retailer and plan name as the bill prints them; if
the postcode is served by two networks, the bill names the one to pass as `network`.

- Take the **hours** and the **clock** of each rate from the published plan and write them into your tariff in
  place of `hours_unknown`. Keep the **rates** from the bill: where they differ from the published ones, the
  owner is on an earlier version. Say in the tariff's `caveats` where the hours came from.
- Published data often leaves out feed-in tiers (they are published in words): keep those from the bill.
- Run `check_bill` again with the completed tariff. It reproduces as before, and is now ready for a plan.
- **Test the hours** when the bill's period began within the last 35 days and the home was connected for all
  of it: `check_bill(..., site_id, test_hours=true)` sets the kWh the site measured in each time window beside
  the kWh the bill prints, on each clock the hours could be on, and says which clock fits. In a state with
  daylight saving the clocks differ by an hour for half the year, enough to misplace a charging window.
- If the hours cannot be found anywhere, say so and ask the owner for the plan's fact sheet. Offer no plan
  meanwhile.

Keep three things apart in your answer: what the bill proved (rates), what came from the published plan
(hours, clock), and what could not be established.

## 6. Save what a plan needs about the home

`set_home_profile(site_id, ...)` keeps these on the owner's computer, next to the API key; called with the
site alone it returns what is saved and what a plan still needs.

| Field | What to ask or do |
|---|---|
| `latitude`, `longitude` | The suburb's position, for the sunlight forecast. Kept to 0.1 degree. Never the address. |
| `reserve_percent` | Charge the owner wants kept for a power cut. The plan buys and sells nothing below it. It is not a setting on the device: covering the home, the battery can still run lower, and the plan warns when it will. A true backup reserve is set in the inverter's own app. Ask; do not assume. |
| `adjustments` | Days when life differs from habit: away (`scale` 0.3), guests (`scale` 1.5), with `from`, `to`, `note`. Ask about the coming days when you plan. |
| `pv_arrays` | Optional: `kwp`, `tilt`, `facing` per array. Left out, the array is sized from what the panels produced under the sunlight there was. |
| `battery_kwh` | Optional. Left out, the usable energy is measured from the site's own history when there is enough of it. |
| `notes` | Anything the owner said about how the home runs, in a line or two, for the next conversation. |

Use habits need no questions: the plan averages the home's own last 28 days at each time of day, working days
and other days apart.

## 7. Make the plan and present it

`plan_home_energy(site_id, hours)` covers the next 24, 48 (default) or 72 hours. It prices three ways of
running the battery on the same forecast and the same tariff: the settings the site is on now, the recommended
time slots replayed as the device would run them, and the solver's best schedule as a yardstick.

Present, in the owner's language and briefly:

1. **The recommendation and what it is worth**: `recommendation.in_words`, and
   `recommendation.gain_of_setting_it_now`: what setting them for the next 24 hours is worth against leaving
   the site alone, "if the forecasts hold" (`gain_if_set_every_day` is the figure when each later day's windows
   are set in turn as well). Never quote the yardstick as a saving. When `change_settings` is false, say the
   present settings are as good as time slots can do for now; `in_words` is then what was compared, not advice,
   and `apply` is present only when the settings in force end within a day (its note says so). When
   `change_settings` is null, the present mode could not be priced: say the gain is against self-consumption.
2. **What it rests on**: the tariff, whether a bill confirmed it and which charges that bill did not show
   (`tariff.not_on_the_bill`); the forecast of use (the home's own habits) and of solar (the weather service,
   per day in `forecast.solar_kwh_by_day`); the battery figures in `assumptions`, saying which were measured.
3. **Every line of `warnings`** that affects the decision, in plain words.
4. **When power is cheap for the home** (`use`): the cheapest and dearest grid hours of the next 24 hours and
   the hours with spare solar. Suggest moving what can be moved (washing, dishwasher, car charging) into them.
   Give the hours; do not put a saving on it.
5. **Later days** (`recommendation.later_days`) are what the next plan will likely set: mention, do not set.
6. Ask whether to set it.

## 8. Set it, only after the owner's yes

`apply` in the plan's reply holds the exact call: `set_energy_mode` with its arguments (time slots for the
next 24 hours, set a few minutes early to run on time). Call it as given, only after the owner says yes to
this plan. If `apply.first` is present, a strategy is running and must be stopped with `end_strategy` first:
that needs the owner's yes as well, so ask for both together.

The setting lasts 24 hours and the site then returns to its previous mode. Afterwards check with
`get_energy_mode`, tell the owner what is set and until when, and arrange the next review before it runs out
(`review_by`). Protection and grid-connection settings and the export limit are never touched.

## 9. Keep watch: the scheduled review

`plan_home_energy(site_id, mode="review")` makes a fresh plan and answers in `review`:

| `advice` | Meaning | What to do |
|---|---|---|
| `none` | Nothing to tell. | Stay quiet. Do not message the owner. |
| `change` | New settings are clearly better, or the ones set through Aivy are about to run out. | When `tell_owner` is true, send `message` in the owner's language and wait for their yes; then section 8. |
| `attention` | Nothing to set, but the days ahead differ from habit (little sun). | When `tell_owner` is true, send `message`; add the cheapest hours from `plan.use`. |

The same news is not repeated within 12 hours: `tell_owner` is then false.

A server cannot start a conversation, so the review runs when the assistant runs it. After the first plan is
set, offer to schedule it with whatever the host has (scheduled tasks, reminders, cron): once early in the
morning, once in mid-afternoon before the evening peak, local time, and at `review_by`. The scheduled
instruction is: "Run plan_home_energy for this site with mode review. If review.tell_owner is true, send me
review.message; otherwise say nothing. Change no setting." If the host cannot schedule anything, say so, and
offer an alert instead (`create_alert`, for example on battery charge below the reserve), which emails the
owner without any assistant running.

When the owner's days change (away, guests, a new car), update `adjustments` and plan again. When a new bill
arrives or the retailer announces new prices, read that bill too: a tariff is proven for the period of its bill.

## 10. What this does not cover

- Business tariffs and demand charges: refused. These tools are for homes.
- Homes billed at wholesale prices that change every half hour (Amber): their price is not a fixed list, so no
  plan is made here; use Ai+ and `plan_discharge`, which work from Amber's own prices.
- Switching appliances: only the battery is scheduled. Flexible use is advice to the owner (section 7, point 4).
- Payments for joining a virtual power plant, concessions, rebates and subsidies.
- Whether another retailer's plan would be cheaper.
- Published plans outside Australia. A bill from anywhere can still be read and proven, because every figure
  comes from the bill; hours then come from the plan's own fact sheet.
