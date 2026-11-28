//! Declaration rendering for the pinned Rustdoc format.

use std::fmt::{self, Write};

use docs_mcp_core::markdown::DOCUMENT_BYTES;
use rustdoc_types::*;

#[derive(Default)]
struct Syntax {
    text: String,
    partial: bool,
}

impl Write for Syntax {
    fn write_str(&mut self, value: &str) -> fmt::Result {
        if value.len() > DOCUMENT_BYTES.saturating_sub(self.text.len()) {
            return Err(fmt::Error);
        }
        self.text.push_str(value);
        Ok(())
    }
}

impl Syntax {
    fn list<T>(
        &mut self,
        values: impl IntoIterator<Item = T>,
        delimiter: &str,
        mut render: impl FnMut(&mut Self, T) -> fmt::Result,
    ) -> fmt::Result {
        for (index, value) in values.into_iter().enumerate() {
            if index != 0 {
                self.write_str(delimiter)?;
            }
            render(self, value)?;
        }
        Ok(())
    }

    fn path(&mut self, path: &Path) -> fmt::Result {
        self.write_str(&path.path)?;
        self.args(path.args.as_deref())
    }

    fn args(&mut self, args: Option<&GenericArgs>) -> fmt::Result {
        match args {
            None => Ok(()),
            Some(GenericArgs::AngleBracketed { args, constraints }) => {
                if args.is_empty() && constraints.is_empty() {
                    return Ok(());
                }
                self.write_char('<')?;
                self.list(args, ", ", |out, arg| match arg {
                    GenericArg::Lifetime(name) => out.write_str(name),
                    GenericArg::Type(ty) => out.ty(ty),
                    GenericArg::Const(value) => out.constant(value),
                    GenericArg::Infer => out.write_char('_'),
                })?;
                if !args.is_empty() && !constraints.is_empty() {
                    self.write_str(", ")?;
                }
                self.list(constraints, ", ", |out, constraint| {
                    out.write_str(&constraint.name)?;
                    out.args(constraint.args.as_deref())?;
                    match &constraint.binding {
                        AssocItemConstraintKind::Equality(term) => {
                            out.write_str(" = ")?;
                            out.term(term)
                        }
                        AssocItemConstraintKind::Constraint(bounds) => out.bounds(": ", bounds),
                    }
                })?;
                self.write_char('>')
            }
            Some(GenericArgs::Parenthesized { inputs, output }) => {
                self.write_char('(')?;
                self.list(inputs, ", ", Self::ty)?;
                self.write_char(')')?;
                self.output(output.as_ref())
            }
            Some(GenericArgs::ReturnTypeNotation) => self.write_str("(..)"),
        }
    }

    fn constant(&mut self, value: &Constant) -> fmt::Result {
        if value.is_literal {
            self.write_str(&value.expr)
        } else {
            write!(self, "{{ {} }}", value.expr)
        }
    }

    fn term(&mut self, term: &Term) -> fmt::Result {
        match term {
            Term::Type(ty) => self.ty(ty),
            Term::Constant(value) => self.constant(value),
        }
    }

    fn ty(&mut self, ty: &Type) -> fmt::Result {
        match ty {
            Type::ResolvedPath(path) => self.path(path),
            Type::Generic(name) | Type::Primitive(name) => self.write_str(name),
            Type::DynTrait(value) => {
                self.write_str("dyn ")?;
                self.list(&value.traits, " + ", |out, value| {
                    out.binder(&value.generic_params)?;
                    out.path(&value.trait_)
                })?;
                if let Some(lifetime) = &value.lifetime {
                    write!(self, " + {lifetime}")?;
                }
                Ok(())
            }
            Type::FunctionPointer(value) => {
                self.binder(&value.generic_params)?;
                self.header(&value.header)?;
                self.write_str("fn")?;
                self.signature(&value.sig, false)
            }
            Type::Tuple(types) => {
                self.write_char('(')?;
                self.list(types, ", ", Self::ty)?;
                if types.len() == 1 {
                    self.write_char(',')?;
                }
                self.write_char(')')
            }
            Type::Slice(ty) => {
                self.write_char('[')?;
                self.ty(ty)?;
                self.write_char(']')
            }
            Type::Array { type_, len } => {
                self.write_char('[')?;
                self.ty(type_)?;
                write!(self, "; {len}]")
            }
            Type::Pat { type_, .. } => {
                self.partial = true;
                self.ty(type_)?;
                self.write_str(" /* pattern unavailable */")
            }
            Type::ImplTrait(bounds) => self.bounds("impl ", bounds),
            Type::Infer => self.write_char('_'),
            Type::RawPointer { is_mutable, type_ } => {
                self.write_str(if *is_mutable { "*mut " } else { "*const " })?;
                self.ty(type_)
            }
            Type::BorrowedRef {
                lifetime,
                is_mutable,
                type_,
            } => {
                self.reference(lifetime.as_deref(), *is_mutable)?;
                self.ty(type_)
            }
            Type::QualifiedPath {
                name,
                args,
                self_type,
                trait_,
            } => {
                self.write_char('<')?;
                self.ty(self_type)?;
                if let Some(trait_) = trait_ {
                    self.write_str(" as ")?;
                    self.path(trait_)?;
                }
                write!(self, ">::{name}")?;
                self.args(args.as_deref())
            }
        }
    }

    fn reference(&mut self, lifetime: Option<&str>, mutable: bool) -> fmt::Result {
        self.write_char('&')?;
        if let Some(lifetime) = lifetime.filter(|lifetime| *lifetime != "'_") {
            write!(self, "{lifetime} ")?;
        }
        if mutable {
            self.write_str("mut ")?;
        }
        Ok(())
    }

    fn bounds(&mut self, prefix: &str, bounds: &[GenericBound]) -> fmt::Result {
        if bounds.is_empty() {
            return Ok(());
        }
        self.write_str(prefix)?;
        self.list(bounds, " + ", |out, bound| match bound {
            GenericBound::TraitBound {
                trait_,
                generic_params,
                modifier,
            } => {
                out.binder(generic_params)?;
                out.write_str(match modifier {
                    TraitBoundModifier::None => "",
                    TraitBoundModifier::Maybe => "?",
                    TraitBoundModifier::MaybeConst => "~const ",
                })?;
                out.path(trait_)
            }
            GenericBound::Outlives(lifetime) => out.write_str(lifetime),
            GenericBound::Use(args) => {
                out.write_str("use<")?;
                out.list(args, ", ", |out, arg| match arg {
                    PreciseCapturingArg::Lifetime(name) | PreciseCapturingArg::Param(name) => {
                        out.write_str(name)
                    }
                })?;
                out.write_char('>')
            }
        })
    }

    fn binder(&mut self, params: &[GenericParamDef]) -> fmt::Result {
        if !params.is_empty() {
            self.write_str("for")?;
            self.params(params)?;
            self.write_char(' ')?;
        }
        Ok(())
    }

    fn params(&mut self, params: &[GenericParamDef]) -> fmt::Result {
        let mut params = params
            .iter()
            .filter(|param| {
                !matches!(
                    param.kind,
                    GenericParamDefKind::Type {
                        is_synthetic: true,
                        ..
                    }
                )
            })
            .peekable();
        if params.peek().is_none() {
            return Ok(());
        }
        self.write_char('<')?;
        self.list(params, ", ", |out, param| match &param.kind {
            GenericParamDefKind::Lifetime { outlives } => {
                out.write_str(&param.name)?;
                out.lifetimes(outlives)
            }
            GenericParamDefKind::Type {
                bounds, default, ..
            } => {
                out.write_str(&param.name)?;
                out.bounds(": ", bounds)?;
                if let Some(default) = default {
                    out.write_str(" = ")?;
                    out.ty(default)?;
                }
                Ok(())
            }
            GenericParamDefKind::Const { type_, default } => {
                write!(out, "const {}: ", param.name)?;
                out.ty(type_)?;
                if let Some(default) = default {
                    write!(out, " = {default}")?;
                }
                Ok(())
            }
        })?;
        self.write_char('>')
    }

    fn lifetimes(&mut self, values: &[String]) -> fmt::Result {
        if !values.is_empty() {
            self.write_str(": ")?;
            self.list(values, " + ", |out, value| out.write_str(value))?;
        }
        Ok(())
    }

    fn where_clause(&mut self, generics: &Generics) -> fmt::Result {
        let mut predicates = generics.where_predicates.iter().filter(|predicate| {
            !matches!(predicate, WherePredicate::BoundPredicate { bounds, .. } if bounds.is_empty())
        }).peekable();
        if predicates.peek().is_some() {
            self.write_str(" where ")?;
            self.list(predicates, ", ", |out, predicate| match predicate {
                WherePredicate::BoundPredicate {
                    type_,
                    bounds,
                    generic_params,
                } => {
                    out.binder(generic_params)?;
                    out.ty(type_)?;
                    out.bounds(": ", bounds)
                }
                WherePredicate::LifetimePredicate { lifetime, outlives } => {
                    out.write_str(lifetime)?;
                    out.lifetimes(outlives)
                }
                WherePredicate::EqPredicate { lhs, rhs } => {
                    out.ty(lhs)?;
                    out.write_str(" = ")?;
                    out.term(rhs)
                }
            })?;
        }
        Ok(())
    }

    fn header(&mut self, header: &FunctionHeader) -> fmt::Result {
        if header.is_const {
            self.write_str("const ")?;
        }
        if header.is_async {
            self.write_str("async ")?;
        }
        if header.is_unsafe {
            self.write_str("unsafe ")?;
        }
        let (abi, unwind) = match &header.abi {
            Abi::Rust => return Ok(()),
            Abi::C { unwind } => ("C", *unwind),
            Abi::Cdecl { unwind } => ("cdecl", *unwind),
            Abi::Stdcall { unwind } => ("stdcall", *unwind),
            Abi::Fastcall { unwind } => ("fastcall", *unwind),
            Abi::Aapcs { unwind } => ("aapcs", *unwind),
            Abi::Win64 { unwind } => ("win64", *unwind),
            Abi::SysV64 { unwind } => ("sysv64", *unwind),
            Abi::System { unwind } => ("system", *unwind),
            Abi::Other(value) => (value.as_str(), false),
        };
        let suffix = if unwind { "-unwind" } else { "" };
        write!(self, "extern \"{abi}{suffix}\" ")
    }

    fn output(&mut self, output: Option<&Type>) -> fmt::Result {
        if let Some(output) = output {
            self.write_str(" -> ")?;
            self.ty(output)?;
        }
        Ok(())
    }

    fn signature(&mut self, signature: &FunctionSignature, receiver: bool) -> fmt::Result {
        self.write_char('(')?;
        self.list(&signature.inputs, ", ", |out, (name, ty)| {
            if receiver && name == "self" {
                match ty {
                    Type::Generic(name) if name == "Self" => return out.write_str("self"),
                    Type::BorrowedRef {
                        lifetime,
                        is_mutable,
                        type_,
                    } if matches!(&**type_, Type::Generic(name) if name == "Self") => {
                        out.reference(lifetime.as_deref(), *is_mutable)?;
                        return out.write_str("self");
                    }
                    _ => {}
                }
            }
            if !name.is_empty() {
                write!(out, "{name}: ")?;
            }
            out.ty(ty)
        })?;
        if signature.is_c_variadic {
            if !signature.inputs.is_empty() {
                self.write_str(", ")?;
            }
            self.write_str("...")?;
        }
        self.write_char(')')?;
        self.output(signature.output.as_ref())
    }
}

pub(super) fn declaration(
    item: &Item,
    name: &str,
    inherited: bool,
) -> Result<Option<(String, bool)>, fmt::Error> {
    let mut out = Syntax::default();
    if !inherited
        && item.visibility == Visibility::Public
        && !matches!(
            item.inner,
            ItemEnum::Impl(_)
                | ItemEnum::Macro(_)
                | ItemEnum::ProcMacro(_)
                | ItemEnum::Primitive(_)
        )
    {
        out.write_str("pub ")?;
    }
    match &item.inner {
        ItemEnum::Module(_) => write!(out, "mod {name} {{ /* see index */ }}")?,
        ItemEnum::Function(value) => {
            out.header(&value.header)?;
            write!(out, "fn {name}")?;
            out.params(&value.generics.params)?;
            out.signature(&value.sig, true)?;
            out.where_clause(&value.generics)?;
        }
        ItemEnum::TypeAlias(value) => {
            write!(out, "type {name}")?;
            out.params(&value.generics.params)?;
            out.where_clause(&value.generics)?;
            out.write_str(" = ")?;
            out.ty(&value.type_)?;
            out.write_char(';')?;
        }
        ItemEnum::AssocType {
            generics,
            bounds,
            type_,
            ..
        } => {
            write!(out, "type {name}")?;
            out.params(&generics.params)?;
            out.bounds(": ", bounds)?;
            if let Some(ty) = type_ {
                out.write_str(" = ")?;
                out.ty(ty)?;
            }
            out.where_clause(generics)?;
            out.write_char(';')?;
        }
        ItemEnum::Trait(value) => {
            if value.is_unsafe {
                out.write_str("unsafe ")?;
            }
            if value.is_auto {
                out.write_str("auto ")?;
            }
            write!(out, "trait {name}")?;
            out.params(&value.generics.params)?;
            out.bounds(": ", &value.bounds)?;
            out.where_clause(&value.generics)?;
            out.write_str(" { /* see members */ }")?;
        }
        ItemEnum::TraitAlias(value) => {
            write!(out, "trait {name}")?;
            out.params(&value.generics.params)?;
            out.bounds(" = ", &value.params)?;
            out.where_clause(&value.generics)?;
            out.write_char(';')?;
        }
        ItemEnum::Struct(value) => {
            write!(out, "struct {name}")?;
            out.params(&value.generics.params)?;
            if matches!(value.kind, StructKind::Tuple(_)) {
                out.write_str("(/* see fields */)")?;
            }
            out.where_clause(&value.generics)?;
            out.write_str(if matches!(value.kind, StructKind::Plain { .. }) {
                " { /* see fields */ }"
            } else {
                ";"
            })?;
        }
        ItemEnum::Enum(value) => {
            write!(out, "enum {name}")?;
            out.params(&value.generics.params)?;
            out.where_clause(&value.generics)?;
            out.write_str(" { /* see variants */ }")?;
        }
        ItemEnum::Union(value) => {
            write!(out, "union {name}")?;
            out.params(&value.generics.params)?;
            out.where_clause(&value.generics)?;
            out.write_str(" { /* see fields */ }")?;
        }
        ItemEnum::Variant(value) => {
            out.write_str(name)?;
            match value.kind {
                VariantKind::Plain => {}
                VariantKind::Tuple(_) => out.write_str("(/* see fields */)")?,
                VariantKind::Struct { .. } => out.write_str(" { /* see fields */ }")?,
            }
            if let Some(discriminant) = &value.discriminant {
                write!(out, " = {}", discriminant.expr)?;
            }
        }
        ItemEnum::StructField(ty) => {
            if !name.bytes().all(|byte| byte.is_ascii_digit()) {
                write!(out, "{name}: ")?;
            }
            out.ty(ty)?;
        }
        ItemEnum::Impl(value) => {
            if value.is_unsafe {
                out.write_str("unsafe ")?;
            }
            out.write_str("impl")?;
            out.params(&value.generics.params)?;
            out.write_char(' ')?;
            if let Some(trait_) = &value.trait_ {
                if value.is_negative {
                    out.write_char('!')?;
                }
                out.path(trait_)?;
                out.write_str(" for ")?;
            }
            out.ty(&value.for_)?;
            out.where_clause(&value.generics)?;
            out.write_str(" { /* see members */ }")?;
        }
        ItemEnum::Constant { type_, const_ } => {
            write!(out, "const {name}: ")?;
            out.ty(type_)?;
            write!(out, " = {};", const_.expr)?;
        }
        ItemEnum::AssocConst { type_, value, .. } => {
            write!(out, "const {name}: ")?;
            out.ty(type_)?;
            if let Some(value) = value {
                write!(out, " = {value}")?;
            }
            out.write_char(';')?;
        }
        ItemEnum::Static(value) => {
            if value.is_unsafe {
                out.write_str("unsafe ")?;
            }
            out.write_str("static ")?;
            if value.is_mutable {
                out.write_str("mut ")?;
            }
            write!(out, "{name}: ")?;
            out.ty(&value.type_)?;
            write!(out, " = {};", value.expr)?;
        }
        ItemEnum::Macro(source) => {
            out.write_str(source)?;
            out.partial = true;
        }
        ItemEnum::ExternType => write!(out, "type {name};")?,
        ItemEnum::ExternCrate { .. }
        | ItemEnum::Use(_)
        | ItemEnum::ProcMacro(_)
        | ItemEnum::Primitive(_) => return Ok(None),
    }
    Ok(Some((out.text, out.partial)))
}
