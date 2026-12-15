/**
 * @name State read consumer
 * @description Readers consuming the AHRS home state through live accessors.
 * @kind problem
 * @problem.severity info
 * @id eoeg/state-read-consumer
 */
import cpp

from FunctionCall fc
where fc.getTarget().getName().regexpMatch("get_home|get_relative_position_NE_home|get_relative_position_D_home")
select fc, "AHRS home state read consumer"
