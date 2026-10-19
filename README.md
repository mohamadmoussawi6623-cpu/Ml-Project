# Ml-Project
# Beirut HVAC Energy Prediction

Machine-learning surrogate modeling project for predicting annual HVAC energy use intensity (HVAC EUI) for a residential building in Beirut.

## Team

- Mohamad Moussawi — mam02@mail.aub.edu
- Zina El Horr — zwe05@mail.aub.edu

## Project Overview

This project uses OpenStudio and EnergyPlus simulations to generate a synthetic dataset of residential building configurations in Beirut.

A Latin Hypercube Sampling design is used to vary eight building and operational parameters:

- Wall insulation thickness
- Roof insulation thickness
- Window-to-wall ratio
- Heating setpoint
- Cooling setpoint
- Glazing U-value
- Solar heat gain coefficient (SHGC)
- Infiltration rate

The target variable is annual HVAC energy use intensity:

HVAC EUI (kWh/m²·year)

## Dataset

The current dataset contains 1,500 successful OpenStudio/EnergyPlus simulation cases.

Main files:

- `lhs_input_samples.csv` — sampled input configurations
- `lhs_results.csv` — simulation inputs and output metrics
- `lhs_openstudio29_production_runner.py` — batch simulation runner
- `edit_openstudio29_case.rb` — OpenStudio model-editing script

## Baseline Model

The initial machine-learning baseline is ordinary linear regression using the eight input variables.

Evaluation metrics:

- Mean Absolute Error (MAE)
- Root Mean Squared Error (RMSE)
- R²

Current validation results:

- MAE: 2.135 kWh/m²·year
- RMSE: 2.909 kWh/m²·year
- R²: 0.940

## Planned Models

Future experiments will compare:

1. Ordinary linear regression
2. Linear regression with polynomial and interaction features
3. Nonlinear tree-based models such as Random Forest or XGBoost

## Software

- OpenStudio 2.9
- EnergyPlus
- Python
- pandas
- scikit-learn
- matplotlib

## Status

Data generation and exploratory analysis are complete. The initial linear-regression baseline has been trained and evaluated. Further model development and comparison are in progress.
