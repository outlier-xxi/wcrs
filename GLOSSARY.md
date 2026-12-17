# Working Capital Risk Scoring

The service assesses the risk of a company's request for working capital.

## Language

**Company**
A business identified by its **Tax ID**. It can submit multiple **Applications** over time.

**Application**
A single request for working capital from a **Company**.

**Tax ID**
The persistent Spanish tax identifier (NIF/CIF) of a **Company**.

**Company details**
A snapshot of a **Company**’s employee count, annual revenue and annual EBITDA as of a given time. An **Application** refers to the snapshot used to assess it.

**Reported activity**
The business activity as described in the **Reference dataset**. Retail alone and retail combined with wholesale are distinct reported activities.

**Sector**
The NACE Rev. 2.1 category assigned to a **Company**. Several **Reported activities** can belong to the same **Sector**.

**Region**
The autonomous community reported for a **Company** in Spain.

**Reference dataset**
A versioned selection of **Applications** used as a baseline for risk scoring. Each eligible **Application** appears once.

**Model version**
A specific implementation of a risk model together with the parameters or learned values that determine how it assesses an **Application**.

**Model deployment**
An occasion when a **Model version** is put into service. Deploying the same version again is a separate deployment.

**Active model**
The **Model version** selected by the latest **Model deployment** for live scoring.
