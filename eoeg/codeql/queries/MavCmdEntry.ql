/**
 * @name MAV command dispatch entry
 * @description Entry point that dispatches MAV_CMD_DO_SET_HOME to its handler.
 * @kind problem
 * @problem.severity info
 * @id eoeg/mav-cmd-entry
 */
import cpp

from FunctionCall fc
where fc.getTarget().getName().matches("handle_command_do_set_home")
select fc, "MAV_CMD_DO_SET_HOME dispatch entry"
