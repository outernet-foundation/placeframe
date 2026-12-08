-- params:
-- identifiers: {api_user}, {orchestration_user}, {auth_user}, {auth_schema}

-- Nobody gets implicit anything
REVOKE ALL ON SCHEMA public         FROM PUBLIC;
REVOKE ALL ON SCHEMA {auth_schema}  FROM PUBLIC;

-- Who may list objects in the schemas
GRANT USAGE ON SCHEMA public        TO {api_user}, {orchestration_user};
GRANT USAGE ON SCHEMA {auth_schema} TO {auth_user}, {api_user};

----------------------------------------------------------------------
-- Function-EXECUTE hardening
----------------------------------------------------------------------

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC;
GRANT  EXECUTE                     ON ALL FUNCTIONS IN SCHEMA public TO {api_user};

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA {auth_schema} FROM PUBLIC;
GRANT  EXECUTE                     ON ALL FUNCTIONS IN SCHEMA {auth_schema} TO {auth_user};

-- (only grant EXECUTE to {api_user} on auth functions if one truly needs it)
