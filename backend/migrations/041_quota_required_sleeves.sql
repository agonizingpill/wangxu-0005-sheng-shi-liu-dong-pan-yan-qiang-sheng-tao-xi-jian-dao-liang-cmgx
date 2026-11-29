-- A quota plan only allocates the sleeves it must cover itself. When a signed
-- shared-reserve agreement covers the reserve part, the requirement drops to
-- the rounded forecast; otherwise it stays at forecast plus the model reserve.
ALTER TABLE quota_plans ADD COLUMN required_sleeves integer;

UPDATE quota_plans p
SET required_sleeves = (e.result->>'recommended_sleeves')::int
FROM wash_estimates e
WHERE p.estimate_id = e.id;

ALTER TABLE quota_plans ALTER COLUMN required_sleeves SET NOT NULL;
