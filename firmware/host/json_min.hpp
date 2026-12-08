#pragma once

// Enough JSON for the replay file: objects, arrays, strings, numbers, bool, null.

#include <cctype>
#include <map>
#include <stdexcept>
#include <string>
#include <vector>

namespace barista_json {

struct Value {
  enum class Kind { Null, Bool, Number, String, Array, Object };
  Kind kind = Kind::Null;
  bool b = false;
  double n = 0;
  std::string s;
  std::vector<Value> a;
  std::map<std::string, Value> o;

  const Value& at(const std::string& key) const { return o.at(key); }
};

class Parser {
 public:
  explicit Parser(const std::string& text) : text_(text) {}

  Value parse() {
    skip();
    Value value = read();
    skip();
    return value;
  }

 private:
  const std::string& text_;
  size_t i_ = 0;

  void skip() {
    while (i_ < text_.size() && std::isspace(static_cast<unsigned char>(text_[i_]))) ++i_;
  }

  char peek() const { return i_ < text_.size() ? text_[i_] : '\0'; }

  Value read() {
    skip();
    const char c = peek();
    if (c == '{') return read_object();
    if (c == '[') return read_array();
    if (c == '"') return read_string();
    if (c == 't' || c == 'f') return read_bool();
    if (c == 'n') return read_null();
    return read_number();
  }

  Value read_object() {
    ++i_;
    Value value;
    value.kind = Value::Kind::Object;
    skip();
    if (peek() == '}') {
      ++i_;
      return value;
    }
    while (true) {
      skip();
      Value key = read_string();
      skip();
      if (peek() != ':') throw std::runtime_error("expected colon");
      ++i_;
      value.o.emplace(key.s, read());
      skip();
      if (peek() == ',') {
        ++i_;
        continue;
      }
      if (peek() == '}') {
        ++i_;
        return value;
      }
      throw std::runtime_error("expected comma or brace");
    }
  }

  Value read_array() {
    ++i_;
    Value value;
    value.kind = Value::Kind::Array;
    skip();
    if (peek() == ']') {
      ++i_;
      return value;
    }
    while (true) {
      value.a.push_back(read());
      skip();
      if (peek() == ',') {
        ++i_;
        continue;
      }
      if (peek() == ']') {
        ++i_;
        return value;
      }
      throw std::runtime_error("expected comma or bracket");
    }
  }

  Value read_string() {
    if (peek() != '"') throw std::runtime_error("expected string");
    ++i_;
    Value value;
    value.kind = Value::Kind::String;
    while (i_ < text_.size() && text_[i_] != '"') {
      if (text_[i_] == '\\') ++i_;
      value.s.push_back(text_[i_++]);
    }
    if (peek() != '"') throw std::runtime_error("unterminated string");
    ++i_;
    return value;
  }

  Value read_number() {
    const size_t start = i_;
    if (peek() == '-') ++i_;
    while (i_ < text_.size() &&
           (std::isdigit(static_cast<unsigned char>(text_[i_])) || text_[i_] == '.' ||
            text_[i_] == 'e' || text_[i_] == 'E' || text_[i_] == '+' || text_[i_] == '-')) {
      ++i_;
    }
    Value value;
    value.kind = Value::Kind::Number;
    value.n = std::stod(text_.substr(start, i_ - start));
    return value;
  }

  Value read_bool() {
    Value value;
    value.kind = Value::Kind::Bool;
    if (text_.compare(i_, 4, "true") == 0) {
      value.b = true;
      i_ += 4;
      return value;
    }
    if (text_.compare(i_, 5, "false") == 0) {
      i_ += 5;
      return value;
    }
    throw std::runtime_error("expected bool");
  }

  Value read_null() {
    if (text_.compare(i_, 4, "null") != 0) throw std::runtime_error("expected null");
    i_ += 4;
    return Value{};
  }
};

}  // namespace barista_json
