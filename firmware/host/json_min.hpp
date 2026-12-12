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
    if (i_ != text_.size()) throw std::runtime_error("unexpected data after the document");
    return value;
  }

 private:
  const std::string& text_;
  size_t i_ = 0;

  void skip() {
    // JSON whitespace only (RFC 8259): no vertical tab or form feed.
    while (i_ < text_.size() &&
           (text_[i_] == ' ' || text_[i_] == '\t' || text_[i_] == '\n' || text_[i_] == '\r')) {
      ++i_;
    }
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
      const char c = text_[i_++];
      if (static_cast<unsigned char>(c) < 0x20) {
        throw std::runtime_error("unescaped control character in string");
      }
      if (c != '\\') {
        value.s.push_back(c);
        continue;
      }
      if (i_ >= text_.size()) break;
      const char e = text_[i_++];
      switch (e) {
        case '"': value.s.push_back('"'); break;
        case '\\': value.s.push_back('\\'); break;
        case '/': value.s.push_back('/'); break;
        case 'b': value.s.push_back('\b'); break;
        case 'f': value.s.push_back('\f'); break;
        case 'n': value.s.push_back('\n'); break;
        case 'r': value.s.push_back('\r'); break;
        case 't': value.s.push_back('\t'); break;
        case 'u': append_utf8(value.s, read_code_point()); break;
        default: throw std::runtime_error("bad escape in string");
      }
    }
    if (peek() != '"') throw std::runtime_error("unterminated string");
    ++i_;
    return value;
  }

  unsigned read_hex4() {
    if (i_ + 4 > text_.size()) throw std::runtime_error("short \\u escape");
    unsigned code = 0;
    for (int k = 0; k < 4; ++k) {
      const char h = text_[i_++];
      code <<= 4;
      if (h >= '0' && h <= '9') {
        code |= static_cast<unsigned>(h - '0');
      } else if (h >= 'a' && h <= 'f') {
        code |= static_cast<unsigned>(h - 'a' + 10);
      } else if (h >= 'A' && h <= 'F') {
        code |= static_cast<unsigned>(h - 'A' + 10);
      } else {
        throw std::runtime_error("bad \\u escape");
      }
    }
    return code;
  }

  // After "\u": one code point, joining a surrogate pair.
  unsigned read_code_point() {
    const unsigned high = read_hex4();
    if (high < 0xD800 || high > 0xDFFF) return high;
    if (high > 0xDBFF || text_.compare(i_, 2, "\\u") != 0) {
      throw std::runtime_error("lone surrogate in \\u escape");
    }
    i_ += 2;
    const unsigned low = read_hex4();
    if (low < 0xDC00 || low > 0xDFFF) throw std::runtime_error("lone surrogate in \\u escape");
    return 0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00);
  }

  static void append_utf8(std::string& out, unsigned code) {
    if (code < 0x80) {
      out.push_back(static_cast<char>(code));
    } else if (code < 0x800) {
      out.push_back(static_cast<char>(0xC0 | (code >> 6)));
      out.push_back(static_cast<char>(0x80 | (code & 0x3F)));
    } else if (code < 0x10000) {
      out.push_back(static_cast<char>(0xE0 | (code >> 12)));
      out.push_back(static_cast<char>(0x80 | ((code >> 6) & 0x3F)));
      out.push_back(static_cast<char>(0x80 | (code & 0x3F)));
    } else {
      out.push_back(static_cast<char>(0xF0 | (code >> 18)));
      out.push_back(static_cast<char>(0x80 | ((code >> 12) & 0x3F)));
      out.push_back(static_cast<char>(0x80 | ((code >> 6) & 0x3F)));
      out.push_back(static_cast<char>(0x80 | (code & 0x3F)));
    }
  }

  bool digit() const { return std::isdigit(static_cast<unsigned char>(peek())) != 0; }

  // JSON number grammar: -?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?
  Value read_number() {
    const size_t start = i_;
    if (peek() == '-') ++i_;
    if (peek() == '0') {
      ++i_;
    } else if (digit()) {
      while (digit()) ++i_;
    } else {
      throw std::runtime_error("expected a value");
    }
    if (peek() == '.') {
      ++i_;
      if (!digit()) throw std::runtime_error("bad number");
      while (digit()) ++i_;
    }
    if (peek() == 'e' || peek() == 'E') {
      ++i_;
      if (peek() == '+' || peek() == '-') ++i_;
      if (!digit()) throw std::runtime_error("bad number");
      while (digit()) ++i_;
    }
    const std::string token = text_.substr(start, i_ - start);
    size_t used = 0;
    Value value;
    value.kind = Value::Kind::Number;
    value.n = std::stod(token, &used);
    if (used != token.size()) throw std::runtime_error("bad number " + token);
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
