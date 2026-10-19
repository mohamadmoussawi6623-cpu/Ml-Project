# OpenStudio 2.9 model editor
#
# Run by:
#   C:\openstudio-2.9.0\bin\openstudio.exe edit_openstudio29_case.rb ...
#
# Arguments:
#   0 input_osm
#   1 output_osm
#   2 wall_ins_m
#   3 roof_ins_m
#   4 wwr
#   5 heating_setpoint_c
#   6 cooling_setpoint_c
#   7 glazing_u_w_m2k
#   8 shgc
#   9 infiltration_ach

require 'openstudio'

if ARGV.length != 10
  abort("Expected 10 arguments, received #{ARGV.length}.")
end

input_osm            = ARGV[0]
output_osm           = ARGV[1]
wall_ins_m           = ARGV[2].to_f
roof_ins_m           = ARGV[3].to_f
target_wwr           = ARGV[4].to_f
heating_c            = ARGV[5].to_f
cooling_c            = ARGV[6].to_f
glazing_u            = ARGV[7].to_f
shgc                  = ARGV[8].to_f
infiltration_ach     = ARGV[9].to_f

raise "Cooling setpoint must be greater than heating setpoint." unless cooling_c > heating_c

# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------

def find_named(objects, exact_name)
  objects.each do |obj|
    return obj if obj.nameString == exact_name
  end

  names = objects.map { |o| o.nameString }
  raise "Could not find '#{exact_name}'. Available include: #{names.take(30)}"
end


def replace_layers(construction, materials)
  while construction.numLayers > 0
    construction.eraseLayer(construction.numLayers - 1)
  end

  materials.each_with_index do |material, i|
    ok = construction.insertLayer(i, material)
    raise "Could not insert layer #{i} into #{construction.nameString}" unless ok
  end
end


def make_xps(model, thickness_m, name)
  xps = OpenStudio::Model::StandardOpaqueMaterial.new(model)
  xps.setName(name)
  xps.setRoughness("Rough")
  xps.setThickness(thickness_m)
  xps.setConductivity(0.029)
  xps.setDensity(28.0)
  xps.setSpecificHeat(1450.0)
  xps.setThermalAbsorptance(0.90)
  xps.setSolarAbsorptance(0.70)
  xps.setVisibleAbsorptance(0.70)
  xps
end


def make_roof_concrete_75mm(model)
  material = OpenStudio::Model::StandardOpaqueMaterial.new(model)
  material.setName("ML Reinforced Concrete 75mm")
  material.setRoughness("MediumRough")
  material.setThickness(0.075)
  material.setConductivity(1.8)
  material.setDensity(2500.0)
  material.setSpecificHeat(840.0)
  material.setThermalAbsorptance(0.90)
  material.setSolarAbsorptance(0.70)
  material.setVisibleAbsorptance(0.70)
  material
end


def set_wall_and_roof_insulation(model, wall_ins_m, roof_ins_m)
  constructions = model.getConstructions
  opaque = model.getStandardOpaqueMaterials

  wall = find_named(constructions, "External Wall")
  roof = find_named(constructions, "Roof")

  plaster = find_named(opaque, "MAT Plaster 20mm")
  masonry_200 = find_named(opaque, "MAT Concrete Masonry Unit 200mm")
  masonry_100 = find_named(opaque, "MAT Concrete Masonry Unit 100mm")
  roof_concrete_150 = find_named(opaque, "MAT Reinforced Concrete 150mm")
  asphalt = find_named(opaque, "MAT Asphalt Roll 5mm")

  if wall_ins_m <= 1.0e-9
    replace_layers(wall, [plaster, masonry_200, plaster])
  else
    wall_xps = make_xps(model, wall_ins_m, "ML Wall XPS #{wall_ins_m.round(5)}m")
    replace_layers(wall, [plaster, masonry_100, wall_xps, masonry_100, plaster])
  end

  if roof_ins_m <= 1.0e-9
    replace_layers(roof, [asphalt, roof_concrete_150, plaster])
  else
    rc75 = make_roof_concrete_75mm(model)
    roof_xps = make_xps(model, roof_ins_m, "ML Roof XPS #{roof_ins_m.round(5)}m")
    replace_layers(roof, [asphalt, rc75, roof_xps, rc75, plaster])
  end
end


def door_like?(ss)
  ["Door", "GlassDoor", "OverheadDoor"].include?(ss.subSurfaceType)
end


def window_like?(ss)
  ["FixedWindow", "OperableWindow"].include?(ss.subSurfaceType)
end


def set_wwr(model, target_wwr)
  walls = model.getSurfaces.select do |s|
    s.surfaceType == "Wall" && s.outsideBoundaryCondition == "Outdoors"
  end

  skipped = []

  walls.each do |wall|
    if wall.subSurfaces.any? { |ss| door_like?(ss) }
      skipped << wall.nameString
      next
    end

    result = wall.setWindowToWallRatio(target_wwr)
    unless result.is_initialized
      raise "WWR creation failed on '#{wall.nameString}'"
    end
  end

  total_wall_area = 0.0
  total_window_area = 0.0

  walls.each do |wall|
    total_wall_area += wall.grossArea

    wall.subSurfaces.each do |ss|
      total_window_area += ss.netArea if window_like?(ss)
    end
  end

  actual = total_wall_area > 0 ? total_window_area / total_wall_area : 0.0
  [actual, skipped]
end


def set_thermostats(model, heating_c, cooling_c)
  heating_schedule = OpenStudio::Model::ScheduleConstant.new(model)
  heating_schedule.setName("ML Heating #{heating_c}C")
  heating_schedule.setValue(heating_c)

  cooling_schedule = OpenStudio::Model::ScheduleConstant.new(model)
  cooling_schedule.setName("ML Cooling #{cooling_c}C")
  cooling_schedule.setValue(cooling_c)

  thermostats = model.getThermostatSetpointDualSetpoints
  raise "No dual-setpoint thermostats found." if thermostats.empty?

  thermostats.each do |thermostat|
    thermostat.setHeatingSetpointTemperatureSchedule(heating_schedule)
    thermostat.setCoolingSetpointTemperatureSchedule(cooling_schedule)
  end
end


def set_simple_glazing(model, u_factor, shgc)
  # SimpleGlazing is ideal for an ML design space parameterized directly
  # by U-factor and SHGC, instead of discrete construction labels.
  simple = OpenStudio::Model::SimpleGlazing.new(model)
  simple.setName("ML Simple Glazing U#{u_factor.round(3)} SHGC#{shgc.round(3)}")
  simple.setUFactor(u_factor)
  simple.setSolarHeatGainCoefficient(shgc)

  construction = OpenStudio::Model::Construction.new(model)
  construction.setName("ML Glazing Construction")
  ok = construction.insertLayer(0, simple)
  raise "Could not add SimpleGlazing layer." unless ok

  changed = 0

  model.getSubSurfaces.each do |ss|
    if ["FixedWindow", "OperableWindow", "GlassDoor"].include?(ss.subSurfaceType)
      ok = ss.setConstruction(construction)
      raise "Could not assign glazing to #{ss.nameString}" unless ok
      changed += 1
    end
  end

  raise "No windows/glass doors found for glazing assignment." if changed == 0
  changed
end


def set_infiltration_ach(model, ach)
  spaces = model.getSpaces
  raise "No spaces found for infiltration assignment." if spaces.empty?

  # Remove existing SpaceInfiltrationDesignFlowRate objects so the sampled
  # ACH is the controlled infiltration input for this experiment.
  model.getSpaceInfiltrationDesignFlowRates.each(&:remove)

  schedule = OpenStudio::Model::ScheduleConstant.new(model)
  schedule.setName("ML Infiltration Always On")
  schedule.setValue(1.0)

  count = 0

  spaces.each do |space|
    infiltration = OpenStudio::Model::SpaceInfiltrationDesignFlowRate.new(model)
    infiltration.setName("ML Infiltration #{space.nameString}")
    infiltration.setAirChangesperHour(ach)
    infiltration.setSchedule(schedule)
    infiltration.setSpace(space)
    count += 1
  end

  count
end

# ----------------------------------------------------------------------------
# Load fresh base model
# ----------------------------------------------------------------------------

translator = OpenStudio::OSVersion::VersionTranslator.new
optional_model = translator.loadModel(OpenStudio::Path.new(input_osm))

raise "Could not load OSM: #{input_osm}" if optional_model.empty?

model = optional_model.get

# ----------------------------------------------------------------------------
# Apply all project parameters
# ----------------------------------------------------------------------------

set_wall_and_roof_insulation(model, wall_ins_m, roof_ins_m)
actual_wwr, skipped = set_wwr(model, target_wwr)
glazing_count = set_simple_glazing(model, glazing_u, shgc)
set_thermostats(model, heating_c, cooling_c)
infiltration_count = set_infiltration_ach(model, infiltration_ach)

# ----------------------------------------------------------------------------
# Save
# ----------------------------------------------------------------------------

ok = model.save(OpenStudio::Path.new(output_osm), true)
raise "Could not save modified model to #{output_osm}" unless ok

puts "SUCCESS"
puts "Output OSM: #{output_osm}"
puts "Wall insulation: #{wall_ins_m} m"
puts "Roof insulation: #{roof_ins_m} m"
puts "Target WWR: #{target_wwr}"
puts "Actual WWR: #{actual_wwr}"
puts "Heating setpoint: #{heating_c} C"
puts "Cooling setpoint: #{cooling_c} C"
puts "Glazing U-factor: #{glazing_u} W/m2-K"
puts "SHGC: #{shgc}"
puts "Infiltration: #{infiltration_ach} ACH"
puts "Glazed subsurfaces changed: #{glazing_count}"
puts "Spaces assigned infiltration: #{infiltration_count}"

unless skipped.empty?
  puts "WWR skipped on door-containing walls: #{skipped.join(', ')}"
end
