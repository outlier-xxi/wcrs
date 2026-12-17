GRANT SELECT ON regions, sectors, models, model_versions, model_deployments TO wcrs_app;
GRANT SELECT, INSERT, UPDATE ON companies TO wcrs_app;
GRANT SELECT, INSERT ON company_details, applications, scoring_results TO wcrs_app;
