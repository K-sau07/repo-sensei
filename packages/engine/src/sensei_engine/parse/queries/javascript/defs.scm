; JavaScript definitions, before the JSX and shared ones (jsx/defs.scm, ecma/defs.scm).

; A field holding a function (save = () => {...}): a method of its class.
(field_definition
  property: (_) @name
  value: [(arrow_function) (function_expression) (generator_function)]) @definition.method

(field_definition
  property: (_) @name) @definition.field
