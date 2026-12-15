/**
 * @name State write sink
 * @description Flow from set_home call sites to the AP_AHRS _home field write.
 * @kind path-problem
 * @problem.severity info
 * @id eoeg/state-write-sink
 */
import cpp
import semmle.code.cpp.dataflow.new.DataFlow

module MyConfiguration implements DataFlow::ConfigSig {
  predicate isSource(DataFlow::Node node) {
    node.asExpr().(FunctionCall).getTarget().getName().matches("%set_home%")
  }

  predicate isSink(DataFlow::Node node) {
    node.asExpr().(Assignment).getLValue().(VariableAccess).getTarget().getName() = "_home"
  }
}

module MyFlow = DataFlow::Global<MyConfiguration>;

import MyFlow::PathGraph

from MyFlow::PathNode source, MyFlow::PathNode sink
where MyFlow::flowPath(source, sink)
select sink.getNode(), source, sink, "AHRS home state write sink reached from set_home"
