# Working Capital Risk Scoring

The service assesses the risk of a company's request for working capital.

## Language

**Company**
A business identified by its **Tax ID**. It can submit multiple **Applications** over time.

**Application**
A single request for working capital from one **Company**. Every **Reassessment** concerns that same **Company**.

**Source system**
The channel through which an **Application** originates. The source system and its own application identifier together identify the **Application**.

**Scoring submission**
An immutable request to assess an **Application** using specific **Company details** and a requested amount.

**Scoring result**
The recorded outcome of one attempt to assess a **Scoring submission**. A high-risk prediction is a successful assessment.

**Reassessment**
A new **Scoring submission** for an existing **Application**, even when the inputs are unchanged.

**Raw prediction**
A test assessment of supplied figures by a **Model version** for troubleshooting or comparison. It is independent of any **Scoring submission**.

**Tax ID**
The persistent Spanish tax identifier (NIF/CIF) of a **Company**.

**Company details**
A snapshot of a **Company**’s employee count, annual revenue and annual EBITDA as of a given time. Each **Scoring submission** refers to the snapshot used for that assessment.

**Reported activity**
The business activity as described in the **Reference dataset**. Retail alone and retail combined with wholesale are distinct reported activities.

**Sector**
The NACE Rev. 2.1 category assigned to a **Company**. Several **Reported activities** can belong to the same **Sector**.

**Region**
The autonomous community reported for a **Company** in Spain.

**Reference dataset**
A versioned selection of **Applications** used as a baseline for risk scoring. Each eligible **Application** appears once.

**Model**
A method for assessing the risk of an **Application**. A **Model** can have several **Model versions**.

**Model version**
A specific implementation of a **Model** together with the parameters or learned values that determine how it assesses an **Application**.

**Model deployment**
An occasion when a **Model version** is put into service. Deploying the same version again is a separate deployment.

**Active model**
The **Model version** selected by the latest **Model deployment** for live scoring.
