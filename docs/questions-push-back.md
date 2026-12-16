### Questions to ask:

Business workflow:
- Notes category `Follow up next quarter`: We need to ask business how do they work with this

Data issues:
- 12 rows have wrong annual_revenue scale
- 9 rows have negative annual_ebitda and pass with low_risk. Should we take this into account in a model or in a code?
- region: We need to standardize region to one of postal code, INE (CODAUTO), ISO 3166-2:ES. And keep in mind that we can go world wide.

