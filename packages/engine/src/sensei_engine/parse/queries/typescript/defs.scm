; TypeScript definitions, before the shared ones (ecma/defs.scm).

(interface_declaration
  name: (_) @name) @definition.interface

(type_alias_declaration
  name: (_) @name) @definition.type

(enum_declaration
  name: (_) @name) @definition.enum

(abstract_class_declaration
  name: (_) @name) @definition.class

; namespace N {...}; declare module "m" {...}
(internal_module
  name: (_) @name) @definition.module

(module
  name: (_) @name) @definition.module

; Overload and ambient signatures (declare function f(): T;), methods without a body.
(function_signature
  name: (_) @name) @definition.function

; Members of interfaces and of object types given a name (type T = {...}, also in an
; intersection); not those of inline types (a parameter's {x: boolean}).
(interface_body
  (method_signature name: (_) @name) @definition.method)

(type_alias_declaration
  value: [(object_type (method_signature name: (_) @name) @definition.method)
          (intersection_type (object_type (method_signature name: (_) @name) @definition.method))])

(abstract_method_signature
  name: (_) @name) @definition.method

; A field holding a function (save = () => {...}): a method of its class.
(public_field_definition
  name: (_) @name
  value: [(arrow_function) (function_expression) (generator_function)]) @definition.method

(public_field_definition
  name: (_) @name) @definition.field

(interface_body
  (property_signature name: (_) @name) @definition.field)

(type_alias_declaration
  value: [(object_type (property_signature name: (_) @name) @definition.field)
          (intersection_type (object_type (property_signature name: (_) @name) @definition.field))])

; declare const x: T;
(program
  (ambient_declaration
    [(lexical_declaration (variable_declarator name: (identifier) @name) @definition.variable)
     (variable_declaration (variable_declarator name: (identifier) @name) @definition.variable)]))
