How this solution names things, for every workspace:

- A deployment is named after its ring, then its customer or region: `prd`, `prd-acme`, `prd-contoso`,
  `prd-north`. `prd` and anything that starts with `prd-` serve customers.
- A customer deployment (`prd-acme`, `prd-contoso`) carries one customer's data; a regional one (`prd-north`)
  carries several. A change to a regional deployment weighs more than the same change to one customer's.
- Every resource carries the tag `managed-by: strata`. A resource without it was made by hand; say so when a plan
  touches one.

How to write:

- English, short sentences, no marketing words.
- Name the resource by its address, as the plan gives it.
