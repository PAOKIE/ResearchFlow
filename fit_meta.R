args <- commandArgs(trailingOnly = TRUE)
if (length(args) != 4L) {
  stop("Run this script through meta.py.", call. = FALSE)
}
if (!requireNamespace("metafor", quietly = TRUE)) {
  stop('Install the R package metafor with install.packages("metafor").', call. = FALSE)
}

out_dir <- args[[1L]]
method <- args[[2L]]
inference <- args[[3L]]
level <- as.numeric(args[[4L]])
data <- read.csv(
  file.path(out_dir, "analysis_input.csv"), fileEncoding = "UTF-8",
  colClasses = "character", na.strings = NULL
)
data$yi <- as.numeric(data$yi)
data$sei <- as.numeric(data$sei)

measure <- data$measure[[1L]]
ratio <- measure %in% c("RR", "OR", "HR")
to_report_scale <- if (ratio) exp else identity

fit_model <- function(rows) {
  metafor::rma.uni(
    yi = rows$yi, sei = rows$sei, method = method, test = inference,
    level = level
  )
}

effect_summary <- function(fit) {
  estimate <- as.numeric(fit$b)
  data.frame(
    studies = fit$k,
    estimate = to_report_scale(estimate),
    ci_lower = to_report_scale(fit$ci.lb),
    ci_upper = to_report_scale(fit$ci.ub),
    estimate_model_scale = estimate,
    se_model_scale = fit$se,
    tau2_model_scale = fit$tau2,
    i2_percent = fit$I2,
    q = fit$QE,
    q_p = fit$QEp
  )
}

model <- fit_model(data)
summary <- cbind(
  data.frame(
    analysis_id = data$analysis_id[[1L]], comparison = data$comparison[[1L]],
    outcome = data$outcome[[1L]], timepoint = data$timepoint[[1L]],
    measure = measure, method = method, inference = inference, confidence_level = level
  ),
  effect_summary(model)
)
write.csv(summary, file.path(out_dir, "effect_summary.csv"), row.names = FALSE, fileEncoding = "UTF-8")

# Use row numbers as plot labels so identifiers work with any PDF font.
plot_labels <- sprintf("Study %02d", seq_len(nrow(data)))
write.csv(
  data.frame(plot_label = plot_labels, study_id = data$study_id, study_label = data$study_label),
  file.path(out_dir, "plot_labels.csv"), row.names = FALSE, fileEncoding = "UTF-8"
)

draw_forest <- function() {
  grDevices::pdf(file.path(out_dir, "forest_plot.pdf"), width = 9, height = max(5, 3 + 0.27 * nrow(data)))
  on.exit(grDevices::dev.off())
  if (ratio) {
    metafor::forest(model, slab = plot_labels, xlab = measure, atransf = exp)
  } else {
    metafor::forest(model, slab = plot_labels, xlab = measure)
  }
}
draw_forest()

if (nrow(data) >= 3L) {
  sensitivity_rows <- lapply(seq_len(nrow(data)), function(index) {
    result <- tryCatch(fit_model(data[-index, , drop = FALSE]), error = identity)
    if (inherits(result, "error")) {
      values <- effect_summary(model)[NA_integer_, , drop = FALSE]
      return(cbind(omitted_study_id = data$study_id[[index]], values, error = conditionMessage(result)))
    }
    cbind(omitted_study_id = data$study_id[[index]], effect_summary(result), error = "")
  })
  write.csv(
    do.call(rbind, sensitivity_rows), file.path(out_dir, "leave_one_out.csv"),
    row.names = FALSE, fileEncoding = "UTF-8"
  )
}

writeLines(
  c(sprintf("metafor %s", utils::packageVersion("metafor")), capture.output(sessionInfo())),
  file.path(out_dir, "session_info.txt")
)
