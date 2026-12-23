# Review of spec 13: findings and what changed

One fresh reviewer read the spec and the code and reproduced each defect against fakes.

| Severity | Finding | Resolution |
| --- | --- | --- |
| high | An opt-out on a row too broken to load was lost | Every address on such a row is left out |
| high | An opt-out was missed for an address in another column, or beside another in a cell | Every address on the row counts |
| high | "Do not contact" on a company's row did nothing | Everyone at the company is left out |
| high | Wordings such as "Do Not Contact - legal" or a withdrawn opt-in were missed | Matched from the start of the cell; an opt-in must be a yes |
| major | A customer listed at a second company, or under another name on one website, was emailed | The company with a deal wins; a deal covers its website |
| major | One unusable job title dropped a whole company | Only that person |
| major | The same few people at a big company were planned each day | The share limit is off for lists; the daily limit stays |
| minor | An address typed as a job title reached the plan | Left empty |
| minor | A wrong type in the emails file, or a damaged import record, crashed | Refused with what to do |
| minor | A renamed company gave its people a second first email | One first email per address, ever |
