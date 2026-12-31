-- Core layer: rebuilt in full from raw on every run, so it can never drift from its sources.
DROP SCHEMA IF EXISTS mart CASCADE;
DROP SCHEMA IF EXISTS core CASCADE;
CREATE SCHEMA core;

-- Adobe's fiscal year ends on the Friday closest to 30 November (52 or 53 weeks).
CREATE TABLE core.fiscal_period (
    fiscal_year  integer NOT NULL,
    period_type  text NOT NULL CHECK (period_type IN ('Q1','Q2','Q3','Q4','H1','9M','FY')),
    period_start date NOT NULL,
    period_end   date NOT NULL,
    weeks        integer GENERATED ALWAYS AS ((period_end - period_start + 1) / 7) STORED,
    data_role    text NOT NULL CHECK (data_role IN ('primary','supplemental')),
    PRIMARY KEY (fiscal_year, period_type),
    CHECK ((period_end - period_start + 1) % 7 = 0)
);

INSERT INTO core.fiscal_period (fiscal_year, period_type, period_start, period_end, data_role)
SELECT y.fy, p.period_type, p.s, p.e, CASE WHEN y.fy <= 2025 THEN 'primary' ELSE 'supplemental' END
FROM (VALUES
    (2019, date '2018-12-01', date '2019-03-01', date '2019-05-31', date '2019-08-30', date '2019-11-29'),
    (2020, date '2019-11-30', date '2020-02-28', date '2020-05-29', date '2020-08-28', date '2020-11-27'),
    (2021, date '2020-11-28', date '2021-03-05', date '2021-06-04', date '2021-09-03', date '2021-12-03'),
    (2022, date '2021-12-04', date '2022-03-04', date '2022-06-03', date '2022-09-02', date '2022-12-02'),
    (2023, date '2022-12-03', date '2023-03-03', date '2023-06-02', date '2023-09-01', date '2023-12-01'),
    (2024, date '2023-12-02', date '2024-03-01', date '2024-05-31', date '2024-08-30', date '2024-11-29'),
    (2025, date '2024-11-30', date '2025-02-28', date '2025-05-30', date '2025-08-29', date '2025-11-28'),
    (2026, date '2025-11-29', date '2026-02-27', date '2026-05-29', date '2026-08-28', date '2026-11-27')
) AS y (fy, s, q1, q2, q3, q4)
CROSS JOIN LATERAL (VALUES
    ('Q1', y.s, y.q1), ('Q2', y.q1 + 1, y.q2), ('Q3', y.q2 + 1, y.q3), ('Q4', y.q3 + 1, y.q4),
    ('H1', y.s, y.q2), ('9M', y.s, y.q3), ('FY', y.s, y.q4)
) AS p (period_type, s, e);

CREATE TABLE core.metric (
    metric_code text PRIMARY KEY,
    kind        text NOT NULL CHECK (kind IN ('duration','instant')),
    statement   text NOT NULL,
    is_required boolean NOT NULL,
    description text NOT NULL
);

INSERT INTO core.metric VALUES
('revenue',                          'duration','income',   true,  'Total revenue'),
('cost_of_revenue',                  'duration','income',   true,  'Total cost of revenue'),
('gross_profit',                     'duration','income',   true,  'Revenue less cost of revenue'),
('research_development',             'duration','income',   true,  'Research and development expense'),
('sales_marketing',                  'duration','income',   true,  'Sales and marketing expense'),
('general_administrative',           'duration','income',   true,  'General and administrative expense'),
('opex_amortization',                'duration','income',   true,  'Amortization of intangibles within operating expenses. Filed under an Adobe-specific tag that the SEC API omits, so transcribed from filings'),
('acquisition_termination_fee',      'duration','income',   false, 'Figma termination fee, FY2024. Zero where Adobe filed an explicit zero, missing where no such line was filed'),
('total_operating_expenses',         'duration','income',   true,  'Total operating expenses'),
('operating_income',                 'duration','income',   true,  'Operating income'),
('net_income',                       'duration','income',   true,  'Net income'),
('operating_cash_flow',              'duration','cash_flow',true,  'Net cash provided by operating activities'),
('capital_expenditure',              'duration','cash_flow',true,  'Purchases of property and equipment, as a positive outflow'),
('stock_based_compensation',         'duration','cash_flow',true,  'Stock-based compensation per the cash flow statement'),
('total_intangible_amortization',    'duration','note',     false, 'All intangible amortization, including the part in cost of revenue. Not the operating expense line'),
('total_assets',                     'instant', 'balance',  true,  'Total assets'),
('total_liabilities',                'instant', 'balance',  true,  'Total liabilities'),
('stockholders_equity',              'instant', 'balance',  true,  'Total stockholders'' equity'),
('deferred_revenue_current',         'instant', 'balance',  true,  'Current deferred revenue'),
('remaining_performance_obligations','instant', 'note',     true,  'Remaining performance obligations; disclosed rounded to $10M');

CREATE TABLE core.metric_tag_map (
    taxonomy    text NOT NULL,
    tag         text NOT NULL,
    metric_code text NOT NULL REFERENCES core.metric,
    PRIMARY KEY (taxonomy, tag)
);

INSERT INTO core.metric_tag_map VALUES
('us-gaap','Revenues','revenue'),
('us-gaap','CostOfRevenue','cost_of_revenue'),
('us-gaap','GrossProfit','gross_profit'),
('us-gaap','ResearchAndDevelopmentExpenseSoftwareExcludingAcquiredInProcessCost','research_development'),
('us-gaap','SellingAndMarketingExpense','sales_marketing'),
('us-gaap','GeneralAndAdministrativeExpense','general_administrative'),
('us-gaap','OtherNonrecurringExpense','acquisition_termination_fee'),
('us-gaap','OperatingExpenses','total_operating_expenses'),
('us-gaap','OperatingIncomeLoss','operating_income'),
('us-gaap','NetIncomeLoss','net_income'),
('us-gaap','NetCashProvidedByUsedInOperatingActivities','operating_cash_flow'),
('us-gaap','PaymentsToAcquirePropertyPlantAndEquipment','capital_expenditure'),
('us-gaap','ShareBasedCompensation','stock_based_compensation'),
('us-gaap','AmortizationOfIntangibleAssets','total_intangible_amortization'),
('us-gaap','Assets','total_assets'),
('us-gaap','Liabilities','total_liabilities'),
('us-gaap','StockholdersEquity','stockholders_equity'),
('us-gaap','DeferredRevenueCurrent','deferred_revenue_current'),
('us-gaap','ContractWithCustomerLiabilityCurrent','deferred_revenue_current'),
('us-gaap','RevenueRemainingPerformanceObligation','remaining_performance_obligations');

-- Transcribed facts carry the metric code as their tag.
INSERT INTO core.metric_tag_map SELECT 'curated', metric_code, metric_code FROM core.metric;

CREATE TABLE core.financial_fact (
    metric_code          text NOT NULL REFERENCES core.metric,
    fiscal_year          integer NOT NULL,
    period_type          text NOT NULL,
    value_usd_m          numeric,
    source_status        text NOT NULL CHECK (source_status IN ('10-K','10-Q','earnings_release','derived','not_reported')),
    audit_status         text NOT NULL CHECK (audit_status IN ('audited','unaudited','not_applicable')),
    selection_reason     text NOT NULL,
    version_count        integer NOT NULL,
    version_spread_usd_m numeric,
    PRIMARY KEY (metric_code, fiscal_year, period_type),
    FOREIGN KEY (fiscal_year, period_type) REFERENCES core.fiscal_period,
    CHECK ((value_usd_m IS NULL) = (source_status = 'not_reported')),
    CHECK ((audit_status = 'not_applicable') = (source_status = 'not_reported'))
);

-- Every value equals the weighted sum of the raw facts listed here.
CREATE TABLE core.fact_input (
    metric_code text NOT NULL,
    fiscal_year integer NOT NULL,
    period_type text NOT NULL,
    fact_id     bigint NOT NULL REFERENCES raw.reported_fact,
    weight      smallint NOT NULL CHECK (weight IN (1, -1)),
    PRIMARY KEY (metric_code, fiscal_year, period_type, fact_id),
    FOREIGN KEY (metric_code, fiscal_year, period_type) REFERENCES core.financial_fact
);

CREATE TABLE core.segment_fact (
    basis        text NOT NULL CHECK (basis IN ('original','publishing_and_advertising')),
    fiscal_year  integer NOT NULL CHECK (fiscal_year <= 2025), -- one reportable segment from FY2026
    segment      text NOT NULL,
    metric_code  text NOT NULL REFERENCES core.metric,
    value_usd_m  numeric NOT NULL,
    source_status text NOT NULL,
    audit_status text NOT NULL,
    fact_id      bigint NOT NULL REFERENCES raw.reported_fact,
    PRIMARY KEY (basis, fiscal_year, segment, metric_code)
);

CREATE TABLE core.dq_result (
    check_name  text NOT NULL,
    subject     text NOT NULL,
    expected    numeric,
    actual      numeric,
    tolerance   numeric NOT NULL,
    status      text NOT NULL CHECK (status IN ('pass','fail','warn','not_testable')),
    detail      text,
    PRIMARY KEY (check_name, subject)
);
